## What changes



## Checklist

- [ ] `python3 -m unittest` passes
- [ ] `uvx ruff check .` is clean
- [ ] README.md matches, if output or options changed

For an advisory:

- [ ] Upstream issue: anomalyco/blood#
- [ ] `lookback verify --only LB-XXXXX` was run on every measured release and the matrix is updated
- [ ] At least one release is `affected`, and the controls pass wherever the result isn't `untestable`
- [ ] The workaround was tried
