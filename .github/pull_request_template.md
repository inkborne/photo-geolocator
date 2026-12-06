## Summary

Describe the problem and the change.

## Verification

- [ ] `python -m compileall -q app tests run.py run_checks.py`
- [ ] `python run_checks.py`
- [ ] Relevant UI or packaged smoke test

## Safety review

- [ ] No API keys, private photos or personal location data were added
- [ ] No browser profiles, run records or generated databases were added
- [ ] Screenshots and reports were redacted
- [ ] The change does not weaken privacy or disclaimer behavior
