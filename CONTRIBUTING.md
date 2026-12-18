# Contributing

Fork the repository, create a topic branch and open a focused pull request. Include the problem, reproduction steps, test output and any hardware used. Keep offline tests independent of real radios, internet and root access.

## Useful first contributions

1. Simulate repeated HCI reset timeouts while the controller address remains visible. Verify recovery backs off, preserves working Wi-Fi and never reboots without explicit local opt-in.
2. Cover duplicate and delayed ACKs across restarts. A matching ACK must never confirm two jobs.
3. Add fixtures for stale forecasts and missing weather data.
4. Build a clean Pi integration guide with pinned dependencies and a mock serial transport.

Use synthetic messages and dummy addresses. Leave owner authorization and rate limits intact. Discuss changes to privileged operations or radio behavior in an issue first.
