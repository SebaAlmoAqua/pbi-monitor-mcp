"""Read-only probe for Azure Synapse Serverless (`ondemand`)."""

from __future__ import annotations

import datetime as _dt
import re
import struct
import time
from typing import Any, Callable, Iterable

from . import AuthTokenError, classify_db_error, elapsed_ms, get_az_access_token, make_result, sanitize_message
from .sql import (
    ODBC_DRIVERS,
    SAMPLE_TOP,
    classify_calmonth_freshness,
    classify_date_freshness,
    column_name,
    compare_columns,
    extract_referenced_objects,
    is_read_only_sql,
    quote_identifier,
    table_object_exists,
    wrap_query,
)

DEFAULT_SERVER = "synw-prd-datalake-eus2-ondemand.sql.azuresynapse.net"
DEFAULT_DATABASE = "ondemand"
CONNECT_TIMEOUT = 15
QUERY_TIMEOUT = 30
SQL_COPT_SS_ACCESS_TOKEN = 1256
TOKEN_TTL_SECONDS = 1200.0

_token_cache: dict[str, Any] = {"token": None, "expires": 0.0}


def clear_token_cache() -> None:
    _token_cache["token"] = None
    _token_cache["expires"] = 0.0


def acquire_entra_token(*, timeout: int = 30) -> str:
    return get_az_access_token("synapse", timeout=timeout)


def _cached_token(token_loader: Callable[[], str], clock: Callable[[], float] = time.monotonic) -> tuple[str, bool]:
    now = clock()
    token = _token_cache.get("token")
    if isinstance(token, str) and token and now < float(_token_cache.get("expires") or 0):
        return token, True
    token = token_loader()
    if not isinstance(token, str) or not token or any(ch.isspace() for ch in token):
        raise AuthTokenError("Azure CLI returned an invalid Synapse access token")
    _token_cache["token"] = token
    _token_cache["expires"] = now + TOKEN_TTL_SECONDS
    return token, False


def pack_access_token(token: str) -> bytes:
    if not isinstance(token, str) or not token or any(ch.isspace() for ch in token):
        raise AuthTokenError("Invalid access token")
    encoded = token.encode("utf-16-le")
    return struct.pack("<I", len(encoded)) + encoded


def resolve_driver(drivers: Iterable[str] | None = None) -> str | None:
    if drivers is None:
        try:
            import pyodbc  # type: ignore

            available = list(pyodbc.drivers())
        except Exception:
            available = []
    else:
        available = list(drivers)
    for driver in ODBC_DRIVERS:
        if driver in available:
            return driver
    return None


def connection_string(server: str, database: str, driver: str) -> str:
    return (
        f"Driver={{{driver}}};Server=tcp:{server},1433;Database={database};"
        "Encrypt=yes;TrustServerCertificate=no;ApplicationIntent=ReadOnly;"
    )


class SynapseProbeError(RuntimeError):
    def __init__(self, error_class: str, message: str) -> None:
        super().__init__(message)
        self.error_class = error_class
        self.message = message


def connect(
    server: str = DEFAULT_SERVER,
    database: str = DEFAULT_DATABASE,
    *,
    driver: str | None = None,
    token_loader: Callable[[], str] | None = None,
    connect_fn: Callable[..., Any] | None = None,
    connect_timeout: int = CONNECT_TIMEOUT,
    query_timeout: int = QUERY_TIMEOUT,
):
    chosen = driver or resolve_driver()
    if not chosen:
        raise SynapseProbeError("connectivity", "No supported SQL Server ODBC driver (17 or 18) is installed")
    loader = token_loader or acquire_entra_token
    if connect_fn is None:
        import pyodbc  # type: ignore

        connect_fn = pyodbc.connect
    cs = connection_string(server, database, chosen)

    def _open(value: str):
        return connect_fn(
            cs,
            attrs_before={SQL_COPT_SS_ACCESS_TOKEN: pack_access_token(value)},
            timeout=connect_timeout,
            autocommit=True,
        )

    def _token(value_loader):
        try:
            return _cached_token(value_loader)
        except AuthTokenError as exc:
            raise SynapseProbeError("auth", str(exc)) from None

    token, cached = _token(loader)

    try:
        try:
            conn = _open(token)
        except Exception as exc:
            lower = sanitize_message(exc).lower()
            if not cached or not any(k in lower for k in ("18456", "token", "login failed", "expired")):
                raise
            clear_token_cache()
            conn = _open(_token(loader)[0])
        conn.timeout = query_timeout
        return conn
    except SynapseProbeError:
        raise
    except Exception as exc:
        error_class, message = classify_db_error(exc)
        raise SynapseProbeError(error_class, message) from None


# Freshness definitions mirroring the Synapse reader (accented column names included).
SYNAPSE_FRESHNESS: tuple[dict[str, Any], ...] = (
    {
        "key": "vmb51",
        "object": "IND.vMB51",
        "fallback_object": "IND.vMB51Consumos",
        "marker_kind": "date",
        "expr": "[fecha_contabilizacion]",
    },
    {
        "key": "pt_stock",
        "object": "BW.vStock_PT_Acuicola_OH20",
        "marker_kind": "date",
        "expr": "[Fecha_Snapshot]",
    },
    {
        "key": "rim_stock",
        "object": "BW.vInformeStockRIM_OH13",
        "marker_kind": "calmonth",
        "expr": "[A\u00f1o_natural/Mes]",
    },
    {
        "key": "oh08",
        "object": "IND.vListaMateriales_OH08",
        "marker_kind": "date",
        "expr": "[Fecha_de_contabilizaci\u00f3n]",
    },
    {
        "key": "pt_consolidado",
        "object": "IND.vPT_Consolidado",
        "marker_kind": "date",
        "expr": "[Fecha de contabilizaci\u00f3n]",
    },
    {
        "key": "plan_compliance",
        "object": "BW.vCumplimientoPlanProd_OH11",
        "marker_kind": "date",
        "expr": "[Fecha_de_contabilizaci\u00f3n]",
    },
    {
        "key": "shoplogix_paros",
        "object": "IND_GOLD.SHOPLOGIX_FACT_PAROS",
        "marker_kind": "date",
        "expr": "TRY_CONVERT(date, [fecha])",
    },
)


def _synapse_identity(conn) -> dict[str, Any]:
    cur = conn.cursor()
    cur.execute("SELECT @@SERVERNAME, DB_NAME()")
    row = cur.fetchone()
    values = list(row) if row else [None, None]
    return {"server_name": values[0], "db_name": values[1]}


def _synapse_object_exists(cur, parts: tuple[str, ...]) -> dict[str, Any]:
    return table_object_exists(cur, parts)


def _freshness_defs_for_query(native_query: str, objects: list[tuple[str, ...]]) -> list[dict[str, Any]]:
    referenced = {".".join(p).casefold() for p in objects}
    table_names = {p[-1].casefold() for p in objects}
    matched: list[dict[str, Any]] = []
    query_lower = (native_query or "").casefold()
    for definition in SYNAPSE_FRESHNESS:
        primary = definition["object"].casefold()
        fallback = str(definition.get("fallback_object") or "").casefold()
        obj_table = primary.split(".")[-1]
        if primary in referenced or (fallback and fallback in referenced):
            matched.append(definition)
        elif obj_table in table_names or (fallback and fallback.split(".")[-1] in table_names):
            matched.append(definition)
        elif re.search(rf"\[\s*{re.escape(definition['object'].split('.')[0])}\s*\]\s*\.\s*\[\s*{re.escape(definition['object'].split('.')[-1])}\s*\]", query_lower):
            matched.append(definition)
    return matched


def _query_max(cur, object_name: str, expr: str):
    parts = object_name.split(".")
    qualified = ".".join(quote_identifier(p) for p in parts)
    cur.execute(f"SELECT MAX({expr}) FROM {qualified}")
    row = cur.fetchone()
    return row[0] if row else None


def _run_synapse_freshness(
    cur,
    definition: dict[str, Any],
    *,
    dataset_id: str,
    model_table: str,
    kind: str,
    reference_date: _dt.date | None = None,
    now: _dt.datetime | None = None,
) -> list[dict[str, Any]]:
    key = definition["key"]
    marker_kind = definition["marker_kind"]
    expr = definition["expr"]
    ref = reference_date or (now.date() if now else _dt.date.today())
    results: list[dict[str, Any]] = []
    used_object = definition["object"]
    fallback_used = False
    started = time.monotonic()
    latest = None
    try:
        try:
            latest = _query_max(cur, definition["object"], expr)
        except Exception as primary_exc:
            fallback = definition.get("fallback_object")
            if not fallback:
                raise
            used_object = fallback
            fallback_used = True
            latest = _query_max(cur, fallback, expr)
    except Exception as exc:
        error_class, message = classify_db_error(exc)
        results.append(
            make_result(
                dataset_id=dataset_id,
                model_table=model_table,
                kind=kind,
                target=used_object,
                check=f"freshness:{key}",
                status="fail",
                error_class=error_class,
                message=f"Freshness check failed for {used_object}: {message}",
                evidence={"dataset": key, "source_object": used_object},
                latency_ms=elapsed_ms(started),
            )
        )
        return results

    future_rows = 0
    future_max = None
    effective = latest
    latest_dt: _dt.datetime | None = None
    if isinstance(latest, _dt.datetime):
        latest_dt = latest
    elif isinstance(latest, _dt.date):
        latest_dt = _dt.datetime(latest.year, latest.month, latest.day)
    if marker_kind == "date" and latest_dt is not None:
        current = now or _dt.datetime.now()
        if latest_dt > current:
            future_max = latest
            try:
                cur.execute(
                    f"SELECT COUNT_BIG(*) FROM {'.'.join(quote_identifier(p) for p in used_object.split('.'))} "
                    f"WHERE {expr} > CAST(GETDATE() AS date)"
                )
                row = cur.fetchone()
                future_rows = int(row[0]) if row and row[0] is not None else 0
                cur.execute(
                    f"SELECT MAX({expr}) FROM {'.'.join(quote_identifier(p) for p in used_object.split('.'))} "
                    f"WHERE {expr} <= CAST(GETDATE() AS date)"
                )
                row = cur.fetchone()
                effective = row[0] if row else None
            except Exception:
                future_rows = max(1, future_rows)
    if marker_kind == "calmonth":
        if latest is not None and not isinstance(latest, str):
            latest = str(latest)
        state = classify_calmonth_freshness(latest, reference_date=ref)
        effective_value: Any = latest
    else:
        effective_dt = None
        if isinstance(effective, _dt.datetime):
            effective_dt = effective
        elif isinstance(effective, _dt.date):
            effective_dt = _dt.datetime(effective.year, effective.month, effective.day)
        elif isinstance(effective, str):
            try:
                effective_dt = _dt.datetime.fromisoformat(effective)
            except ValueError:
                effective_dt = None
        state = classify_date_freshness(effective_dt, reference_date=ref)
        effective_value = effective.isoformat() if hasattr(effective, "isoformat") else effective
    latest_value = latest.isoformat() if hasattr(latest, "isoformat") else latest
    message = f"{key} ({used_object}): state={state['state']} marker={latest_value} age_days={state['age_days']}"
    if fallback_used:
        message += " [fallback view used]"
    if future_rows:
        message += f" ({future_rows} future-dated row(s) excluded)"
    evidence = {
        "dataset": key,
        "source_object": used_object,
        "primary_object": definition["object"],
        "fallback_used": fallback_used,
        "marker_kind": marker_kind,
        "latest_marker": latest_value,
        "effective_marker": effective_value,
        "future_rows": future_rows,
        "future_max": future_max.isoformat() if hasattr(future_max, "isoformat") else future_max,
        "age_days": state["age_days"],
        "state": state["state"],
    }
    results.append(
        make_result(
            dataset_id=dataset_id,
            model_table=model_table,
            kind=kind,
            target=used_object,
            check=f"freshness:{key}",
            status=state["status"],
            error_class=state["error_class"],
            message=message,
            evidence=evidence,
            latency_ms=elapsed_ms(started),
        )
    )
    if future_rows:
        results.append(
            make_result(
                dataset_id=dataset_id,
                model_table=model_table,
                kind=kind,
                target=used_object,
                check=f"future_dated_rows:{key}",
                status="warn",
                error_class="bad_values",
                message=(
                    f"{used_object} has {future_rows} future-dated row(s), max "
                    f"{future_max.isoformat() if hasattr(future_max, 'isoformat') else future_max}; "
                    "excluded from freshness evaluation"
                ),
                evidence={
                    "dataset": key,
                    "source_object": used_object,
                    "future_rows": future_rows,
                    "future_max": future_max.isoformat() if hasattr(future_max, "isoformat") else future_max,
                    "latest_marker": latest_value,
                    "effective_marker": effective_value,
                },
                latency_ms=elapsed_ms(started),
            )
        )
    return results


def probe_source(
    source: dict[str, Any],
    dataset_id: str,
    *,
    context: dict[str, Any] | None = None,
    token_loader: Callable[[], str] | None = None,
    connect_fn: Callable[..., Any] | None = None,
    driver: str | None = None,
    reference_date: _dt.date | None = None,
    now: _dt.datetime | None = None,
) -> list[dict[str, Any]]:
    """Probe one Synapse source configuration and return result dicts."""
    context = context if context is not None else {}
    model_table = str(source.get("model_table") or "")
    kind = str(source.get("kind") or "synapse")
    raw_server = str(source.get("server") or DEFAULT_SERVER).strip()
    database = str(source.get("database") or DEFAULT_DATABASE).strip()
    server = raw_server
    if server.lower().endswith(".sql.azuresynapse.net") and not server.lower().startswith("tcp:"):
        pass
    target = f"{server}/{database}"
    native_query = str(source.get("native_query") or "").strip()
    expected_columns = source.get("columns") or []
    results: list[dict[str, Any]] = []
    started = time.monotonic()

    try:
        conn = connect(server, database, driver=driver, token_loader=token_loader, connect_fn=connect_fn)
    except SynapseProbeError as exc:
        results.append(
            make_result(
                dataset_id=dataset_id,
                model_table=model_table,
                kind=kind,
                target=target,
                check="connectivity",
                status="fail",
                error_class=exc.error_class,
                message=f"Synapse connection to {target} failed: {exc.message}",
                evidence={"server": server, "database": database},
                latency_ms=elapsed_ms(started),
            )
        )
        return results

    try:
        cur = conn.cursor()
        identity = _synapse_identity(conn)
        driver_used = driver or resolve_driver() or "unknown"
        results.append(
            make_result(
                dataset_id=dataset_id,
                model_table=model_table,
                kind=kind,
                target=target,
                check="connectivity",
                status="ok",
                error_class=None,
                message=f"Connected read-only to Synapse {identity.get('server_name')} database {identity.get('db_name')}",
                evidence={"server": server, "database": database, "driver": driver_used, **identity},
                latency_ms=elapsed_ms(started),
            )
        )
        if native_query:
            if not is_read_only_sql(native_query):
                results.append(
                    make_result(
                        dataset_id=dataset_id,
                        model_table=model_table,
                        kind=kind,
                        target=target,
                        check="native_query_guard",
                        status="fail",
                        error_class="unknown",
                        message="Native query rejected: only a single read-only SELECT/WITH statement is allowed",
                        evidence={"query_preview": sanitize_message(native_query, 160)},
                        latency_ms=elapsed_ms(started),
                    )
                )
                return results
            objects = extract_referenced_objects(native_query)
            missing_object = False
            for parts in objects[:25]:
                object_started = time.monotonic()
                qualified = ".".join(parts)
                check = f"object:{qualified}"
                try:
                    # Synapse INFORMATION_SCHEMA.TABLES only lists current database objects.
                    exists = _synapse_object_exists(cur, parts[-2:] if len(parts) > 2 else parts)
                except Exception as exc:
                    error_class, message = classify_db_error(exc)
                    results.append(
                        make_result(
                            dataset_id=dataset_id,
                            model_table=model_table,
                            kind=kind,
                            target=target,
                            check=check,
                            status="fail",
                            error_class=error_class,
                            message=f"Object existence check failed for {qualified}: {message}",
                            latency_ms=elapsed_ms(object_started),
                        )
                    )
                    continue
                if exists.get("exists"):
                    matched = exists.get("matched") or []
                    results.append(
                        make_result(
                            dataset_id=dataset_id,
                            model_table=model_table,
                            kind=kind,
                            target=target,
                            check=check,
                            status="ok",
                            error_class=None,
                            message=f"{qualified} exists ({', '.join(matched)})",
                            evidence={"object": qualified, "matched": matched},
                            latency_ms=elapsed_ms(object_started),
                        )
                    )
                else:
                    missing_object = True
                    results.append(
                        make_result(
                            dataset_id=dataset_id,
                            model_table=model_table,
                            kind=kind,
                            target=target,
                            check=check,
                            status="fail",
                            error_class="object_missing",
                            message=f"Referenced object {qualified} was not found in Synapse catalog",
                            evidence={
                                "object": qualified,
                                "same_name_other_schema": exists.get("same_name_other_schema") or [],
                            },
                            latency_ms=elapsed_ms(object_started),
                        )
                    )
            if not missing_object:
                schema_started = time.monotonic()
                schema_columns: list[str] = []
                schema_ok = False
                try:
                    cur.execute(wrap_query(native_query, 0))
                    schema_columns = [d[0] for d in (cur.description or [])]
                    schema_ok = True
                    results.append(
                        make_result(
                            dataset_id=dataset_id,
                            model_table=model_table,
                            kind=kind,
                            target=target,
                            check="schema",
                            status="ok",
                            error_class=None,
                            message=f"Native query compiled; {len(schema_columns)} column(s) returned",
                            evidence={"returned_columns": schema_columns},
                            latency_ms=elapsed_ms(schema_started),
                        )
                    )
                except Exception as exc:
                    error_class, message = classify_db_error(exc)
                    results.append(
                        make_result(
                            dataset_id=dataset_id,
                            model_table=model_table,
                            kind=kind,
                            target=target,
                            check="schema",
                            status="fail",
                            error_class=error_class,
                            message=f"Native query schema validation failed: {message}",
                            evidence={"query_preview": sanitize_message(native_query, 200)},
                            latency_ms=elapsed_ms(schema_started),
                        )
                    )
                if schema_ok:
                    col_started = time.monotonic()
                    expected_list = [column_name(c) for c in expected_columns if column_name(c)] if isinstance(expected_columns, list) else []
                    if not expected_list:
                        results.append(
                            make_result(
                                dataset_id=dataset_id,
                                model_table=model_table,
                                kind=kind,
                                target=target,
                                check="columns",
                                status="skipped",
                                error_class=None,
                                message="No expected columns in inventory to compare",
                                evidence={"returned_columns": schema_columns},
                                latency_ms=elapsed_ms(col_started),
                            )
                        )
                    else:
                        diff = compare_columns(expected_list, schema_columns)
                        if diff["missing"]:
                            results.append(
                                make_result(
                                    dataset_id=dataset_id,
                                    model_table=model_table,
                                    kind=kind,
                                    target=target,
                                    check="columns",
                                    status="fail",
                                    error_class="column_mismatch",
                                    message=f"Expected column(s) missing from native query: {', '.join(diff['missing'])}",
                                    evidence=diff,
                                    latency_ms=elapsed_ms(col_started),
                                )
                            )
                        else:
                            results.append(
                                make_result(
                                    dataset_id=dataset_id,
                                    model_table=model_table,
                                    kind=kind,
                                    target=target,
                                    check="columns",
                                    status="ok",
                                    error_class=None,
                                    message="Native query columns match expected columns",
                                    evidence=diff,
                                    latency_ms=elapsed_ms(col_started),
                                )
                            )
                sample_started = time.monotonic()
                try:
                    cur.execute(wrap_query(native_query, SAMPLE_TOP))
                    rows = cur.fetchmany(SAMPLE_TOP)
                    row_count = len(rows)
                    results.append(
                        make_result(
                            dataset_id=dataset_id,
                            model_table=model_table,
                            kind=kind,
                            target=target,
                            check="sample",
                            status="ok" if row_count > 0 else "warn",
                            error_class=None,
                            message=(
                                f"Sample query returned {row_count} row(s)"
                                if row_count
                                else "Sample query executed but returned 0 rows"
                            ),
                            evidence={
                                "row_count": row_count,
                                "top": SAMPLE_TOP,
                                "columns": [d[0] for d in (cur.description or [])],
                            },
                            latency_ms=elapsed_ms(sample_started),
                        )
                    )
                except Exception as exc:
                    error_class, message = classify_db_error(exc)
                    results.append(
                        make_result(
                            dataset_id=dataset_id,
                            model_table=model_table,
                            kind=kind,
                            target=target,
                            check="sample",
                            status="fail",
                            error_class=error_class,
                            message=f"Sample query failed: {message}",
                            latency_ms=elapsed_ms(sample_started),
                        )
                    )
            # Freshness for known datasets referenced by this source (once per dataset run).
            for definition in _freshness_defs_for_query(native_query, objects):
                freshness_key = f"{server.casefold()}/{definition['key']}"
                done = context.setdefault("synapse_freshness_done", set())
                if freshness_key in done:
                    continue
                results.extend(
                    _run_synapse_freshness(
                        cur,
                        definition,
                        dataset_id=dataset_id,
                        model_table=model_table,
                        kind=kind,
                        reference_date=reference_date,
                        now=now,
                    )
                )
                done.add(freshness_key)
    except Exception as exc:
        error_class, message = classify_db_error(exc)
        results.append(
            make_result(
                dataset_id=dataset_id,
                model_table=model_table,
                kind=kind,
                target=target,
                check="probe",
                status="fail",
                error_class=error_class,
                message=f"Unexpected Synapse probe error: {message}",
                latency_ms=elapsed_ms(started),
            )
        )
    finally:
        try:
            conn.close()
        except Exception:
            pass
    return results
