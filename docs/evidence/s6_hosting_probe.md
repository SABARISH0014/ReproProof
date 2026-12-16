# Hosting probe result (quick tunnel, 2026-12-13)

Setup: `scripts/probe_hosting.py` on 127.0.0.1:8787 with the default 150-second job, bearer token auth, exposed through a Cloudflare quick tunnel (cloudflared, QUIC). Client: `curl.exe` on the same Windows laptop, reaching the probe through the public tunnel URL.

- Connectivity pre-checks (DNS, UDP/QUIC, TCP/HTTP2): all passed on this network.
- `/health` was reachable without a token. `/whoami` without a token returned 401. With the token it returned 200 and listed the forwarding headers `CF-Connecting-IP` and `X-Forwarded-For`. The probe saw the request as HTTP/1.1 (cloudflared to origin). The reported client address is not recorded here.
- SSE: the stream delivered all 150 progress events in order, then `event: done`. The connection opened about 60 seconds into the job, so events 1 to 59 were replayed at once. It then stayed open for about 90 seconds until the job finished. Keep-alive comments are sent on a 15-second timer. They appeared after events 74, 89, 104, 119, 134 and 149, one every 15 events at one event per second.
- Polling endpoint: five polls 10 seconds apart returned 1, 12, 23, 34 and 44 events, about 11 per 10 seconds including request time.
- Phone on mobile data (15 Dec 2026): the public /health URL returned {"status": "ok"} from a phone with Wi-Fi off, so the tunnel is reachable from a different network. The authenticated endpoints were not tried from the phone; they were tested from a second machine on 16 Dec 2026 (see the section at the end).
- Live versus buffered delivery (measured 15 Dec 2026): through the quick tunnel the 60 events of a 60-second job arrived about 61 seconds after the job was created (when the job finished), all within about 30 ms. Directly against the probe on 127.0.0.1 the same events arrived one per second. The quick tunnel therefore buffers the stream, so SSE is not live through it.
- First attempt: a wrongly pasted token gave 401, and several requests printed status `000` (no HTTP response). After generating a fresh token, every request succeeded. The `000` results were not investigated.

Decision: over the quick tunnel, clients poll GET /jobs/ID (fields progress_events and state) for progress. SSE stays in the design only as an enhancement used where it is verified live; re-test through the tunnel when the real API server exists (v0.6), because buffering may depend on the server. Keep-alive at least every 15 seconds. The phone /health check passed on 15 Dec 2026, and the authenticated check from a second network passed on 16 Dec 2026.
Limits: quick tunnel URLs are random per run and have no uptime guarantee. A stable hostname needs a named tunnel with a Cloudflare account and a domain (possible cost: guide approval item). College network tested 15 Dec 2026, see the section below.

## College network check (15 Dec 2026)

- From the college network, `cloudflared tunnel --url` failed at the first step: the request to api.trycloudflare.com on port 443 was refused. `curl -4` and `curl -6` to that host both returned no response (000). github.com returned 200 on the same network, so general HTTPS works and only this service is blocked.
- On the phone hotspot (the network the project has been developed on), api.trycloudflare.com answered (HTTP 405 to a plain GET), a new tunnel registered, and /health returned 200 through the public address.
- A device on the college Wi-Fi opened the public /health address of the hotspot tunnel and got {"status": "ok"}. So campus devices can view a tunnelled demo; only creating a tunnel from the campus network is blocked.
- Consequence: start the tunnel from the hotspot or another unfiltered network, never from the college network. A tunnel from the college network would need the college IT to allow *.trycloudflare.com.
- Not tested: a stable hostname (needs a Cloudflare account and a domain, possible cost, listed as a guide approval item). Fallback for demos: the server prints its new tunnel address at startup. Authenticated endpoints from a second network were tested on 16 Dec 2026; see the next section.

## Authenticated test from a second network (16 Dec 2026)

- Time: about 11:26 IST on 16 Dec 2026.
- Server: the probe on the developer laptop, connected to the phone hotspot and exposed through a Cloudflare quick tunnel.
- Client: a friend's laptop on the PSG network, so both the machine and the network differed from the server's. It called the probe's `/whoami` endpoint through the public tunnel address.
- Results:
  - No token: HTTP 401.
  - Wrong token: HTTP 401.
  - Correct token: HTTP 200.
- Afterwards the probe and the tunnel were stopped. The token was used for this test only.
- The token, the tunnel hostname and client addresses are not recorded here.