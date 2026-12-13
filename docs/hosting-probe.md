# Hosting probe

Run these commands from the repository root in PowerShell. The first command
generates a temporary token in the current shell's environment. The server uses
only the Python standard library and reads its token from
`REPROPROOF_PROBE_TOKEN`.

```powershell
$env:REPROPROOF_PROBE_TOKEN = python -c "import secrets; print(secrets.token_urlsafe(32))"
$probe = Start-Job -ArgumentList (Get-Location).Path -ScriptBlock {
    param($repo)
    Set-Location -LiteralPath $repo
    python scripts/probe_hosting.py --host 127.0.0.1 --port 8787 --duration 150
}
```

Once the server is listening, run these commands in the same PowerShell session.
If you have a hosting or tunnel endpoint, point it at the probe and set
`$base` to its base address to run the same checks through it.

```powershell
$base = 'http://127.0.0.1:8787'
$headers = @{ Authorization = "Bearer $env:REPROPROOF_PROBE_TOKEN" }
Invoke-RestMethod "$base/health"
Invoke-RestMethod "$base/whoami" -Headers $headers
$job = Invoke-RestMethod "$base/jobs" -Method Post -Headers $headers
$path = "$base/jobs/$($job.job_id)"
Invoke-RestMethod $path -Headers $headers
curl.exe --no-buffer -H "Authorization: Bearer $env:REPROPROOF_PROBE_TOKEN" "$path/events"
Invoke-RestMethod $path -Headers $headers
```

- `/health` checks basic reachability without credentials.
- `/whoami` checks authenticated routing, the request HTTP version seen by
  the probe, and forwarding metadata. It reports the names of the forwarding
  headers present and chooses the client address from `CF-Connecting-IP`, the
  first address in `X-Forwarded-For`, or the socket peer, in that order. The
  forwarding headers are caller-controlled metadata. The response time is UTC.
- The event stream checks whether the path delivers one progress event per
  second, passes keep-alive comments every 15 seconds while connected, and
  stays open through the `done` event. Events produced before a client
  subscribes are replayed immediately. The polling endpoint reports the
  current progress count and whether the job is running or done.

Stop the background job and clear the temporary token when finished.

```powershell
Stop-Job $probe
Remove-Job $probe
Remove-Item Env:REPROPROOF_PROBE_TOKEN
```

For foreground use, run `python scripts/probe_hosting.py` with the token
already set and press Ctrl+C to stop it. Its defaults are the same as the
explicit arguments above.
