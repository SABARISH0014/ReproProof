# Hosting probe result (quick tunnel, 2026-12-13)

Setup: `scripts/probe_hosting.py` on 127.0.0.1:8787 with the default 150-second job, bearer token auth, exposed through a Cloudflare quick tunnel (cloudflared, QUIC). Client: `curl.exe` on the same Windows laptop, reaching the probe through the public tunnel URL.

- Connectivity pre-checks (DNS, UDP/QUIC, TCP/HTTP2): all passed on this network.
- `/health` was reachable without a token. `/whoami` without a token returned 401. With the token it returned 200 and listed the forwarding headers `CF-Connecting-IP` and `X-Forwarded-For`. The probe saw the request as HTTP/1.1 (cloudflared to origin). The reported client address is not recorded here.
- SSE: the stream delivered all 150 progress events in order, then `event: done`. The connection opened about 60 seconds into the job, so events 1 to 59 were replayed at once. It then stayed open for about 90 seconds until the job finished. Keep-alive comments are sent on a 15-second timer. They appeared after events 74, 89, 104, 119, 134 and 149, one every 15 events at one event per second.
- Polling endpoint: five polls 10 seconds apart returned 1, 12, 23, 34 and 44 events, about 11 per 10 seconds including request time.
- Phone on mobile data: not tested.
- Live (one event per second) versus buffered delivery: not measured. The curl output had no arrival times, and the order of events and keep-alives is fixed by the server, so it does not show whether the tunnel buffered the stream.
- First attempt: a wrongly pasted token gave 401, and several requests printed status `000` (no HTTP response). After generating a fresh token, every request succeeded. The `000` results were not investigated.

Decision: use SSE for progress, with polling as the fallback, and send a keep-alive at least every 15 seconds. This rests on the curl test above. Live delivery and the phone check are still unconfirmed.
Limits: quick tunnel URLs are random per run and have no uptime guarantee. A stable hostname needs a named tunnel with a Cloudflare account and a domain (possible cost: guide approval item). Not yet tested from the college network.
