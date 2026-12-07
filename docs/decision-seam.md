# The decision seam (decision D4)

Every size, placement and warm-set decision sandredu makes goes through one plugin interface, so a provider can plug
in its own model without changing sandredu.

- A model plugs in as a stevedore plugin in the `sandredu.seam` namespace: an out-of-tree Python package installed
  into the sandredu images (through Kolla's `pip_packages` customisation or a derived image), chosen with
  `[seam] driver = <name>`.
- The plugin implements `DecisionSeam` (`sandredu/seam/base.py`): `size()`, `place()`, `warm_targets()` and
  `observe()`. `size()` runs on the hot path of a create in the API; the other three do not.
- **A remote model, kept off the hot path: the `remote` plugin** (`sandredu/seam/remote.py`, `[seam] driver =
  remote`, tested in `tests/unit/test_seam_remote.py` against a fake model service). The model service implements
  four endpoints and needs no sandredu code: `GET /v1/policy` (the size per template, fetched every 30 s in the
  background, so a create never waits for the model), `POST /v1/place` (orders the candidates Placement returned;
  200 ms timeout, then the default ordering), `POST /v1/warm-targets` (warm sets per host and shape; 2 s timeout,
  then the default targets; unknown hosts and templates are dropped) and `POST /v1/events` (observations in batches;
  a full queue drops the oldest). Requests are HMAC-signed like the data path when `[seam_remote] secret` is set. A
  model that must run in-process instead implements the same four calls as the methods of its own stevedore plugin.
- **Signals**: a create's body accepts `signals` (free form) and passes them to `size()` and `place()`, so the caller
  can tell the model what the sandbox is for. `observe()` receives every outcome (warm hit or cold, timings,
  lifetime), for a model to learn from.
