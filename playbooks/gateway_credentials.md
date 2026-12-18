# Playbook: Gateway, credentials, auth, and IP mismatch

Use this playbook for refresh failures originating from the on-premises data
gateway, source credential expiry, authentication rejection, or network/IP
allowlist mismatches.

## When to use

- Refresh errors with `DM_GWPipeline_Gateway_*`, credential/authentication
  messages, `401`/`403`, or connectivity failures.
- Probe `error_class`: `auth`, `access_denied`, `connectivity`, `timeout`.
- Cause codes: `credentials_expired`, `gateway_refresh_failure`, `gateway_timeout`,
  `source_authentication_failed`, `source_access_denied`, `source_unreachable`,
  `source_connectivity_error`.

## Triage steps (read-only first)

1. Open the incident: `python -m pbimon incidents show <case_id>`.
2. Record the refresh `request_id` and error code from the report.
3. Check gateway health and binding:
   - Confirm the dataset is bound to the intended gateway cluster.
   - Check gateway service status and recent gateway logs for the request ID.
   - Verify the gateway machine/account can reach the source host and port.
4. Check credentials:
   - Dataset settings -> Data source credentials: reauthenticate OAuth /
     service principal / SQL credentials as required.
   - For gateway credential mapping, confirm the dataset owner mapping is valid.
   - Check service principal/client secret expiry dates and rotation owners.
5. Check IP/network allowlists:
   - Compare the gateway outbound IP (or Fabric region IPs for cloud connections)
     against source firewall/allowlist rules.
   - Confirm no recent IP change, VPN outage, DNS change, or certificate expiry.
6. Never print or store secrets in incident notes or reports. `pbimon` scrubs
   common secret patterns, but reports should still reference credential objects,
   not values.

## Remediation by cause

- `credentials_expired`: reauthenticate the source credential in Power BI Service
  and retry refresh.
- `gateway_refresh_failure`: restart/heal gateway if unhealthy, validate credentials
  mapping, retry; escalate to gateway admin if repeatable.
- `gateway_timeout` / `query_timeout`: optimize the source query or raise timeout
  only after confirming the query duration.
- `source_authentication_failed` / `source_access_denied`: fix identity permissions
  or token/secret at the source.
- `source_unreachable` / `source_connectivity_error`: fix firewall/allowlist, DNS,
  VPN, or source availability; verify from gateway host.

## Close the incident

After the fix:

```powershell
python -m pbimon incidents resolve <case_id> --cause <cause_code> --resolution <resolution_code> --notes "changed credential / updated allowlist / restarted gateway"
python -m pbimon incidents verify <case_id>
```

`pbimon` never triggers refreshes or publishes changes. Confirm the next scheduled
or manually approved refresh reaches Completed before or during verification.
