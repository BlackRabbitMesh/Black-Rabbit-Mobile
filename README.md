# Black Rabbit Mobile

A Raspberry Pi companion for one MeshCore radio. A community can share notices over the mesh, request forecasts by ZIP code, and check which stations the receiver has heard.

**4.0.0-dev.1 · Source preview** for contributors. Start with the offline tests. The field node runs on a Raspberry Pi 3 B+ with a USB companion and a phone tether. This snapshot has no installer, credentials, device profiles or bundled firmware. It has not been validated on a clean Pi.

## Try it without a radio

On Linux with Python 3.11 or newer and system time zone data, run from the repository root

    python3 -B -m unittest discover -s tests -v

The tests use an in-memory database and a stub radio worker. Add a regression case in tests/test_offline.py before changing a handler.

## Where to start

| Area | Entry points | Examples on a configured node |
| --- | --- | --- |
| Bulletin board | usa/county.py | On #nccboard send `!help`, `!latest` or `!post Hello` |
| US forecasts | usa/zipweather.py and usa/brtools.py | On #weather send `!wx 10001` or `!alerts 10001` |
| Radio and check-ins | usa/brtools.py | Send `!br rf` on #test or `!br in` by DM |
| Opt-in mail | usa/dispatchbox.py | Approved contacts use `!relay alias text`, `!receipt 1` and `!got 1` |
| Network recovery | usa/guard.py and usa/diag.py | Review the watchdog logic offline |

The logger in usa/local.py connects through the local proxy. worker.py loads shared code from core/. Messages pass through the board, permission checks and command handlers before entering the outbound queue. Weather queries require internet access on the node. A radio acknowledgment does not establish that someone read a message.

## Integration boundaries

The field setup uses Linux, BlueZ, NetworkManager, systemd, SQLite, Flask, PyCryptodome and the MeshCore Python client. The USB proxy, separately installed agessaman/meshcore-bot, OS service definitions, radio provisioning and proposed !menu extension are outside this snapshot. The historical usa/checkplus.py suite requires the full integration environment. Do not run the services on a production host from this checkout. The privileged guard has blank device identities and its command-line entry point is disabled until provisioned.

See [CONTRIBUTING.md](CONTRIBUTING.md) for first tasks and [SECURITY.md](SECURITY.md) before sharing logs.
