## Open contributions

Open contributions to this StatePort Catalog repository are welcome. This template applies only to this catalog repository.

Automated CI checks validate `catalog.json`, license files, and app descriptors as data only. Submitted apps are never executed automatically in CI or during initial review.

## Practical job

Describe the practical job this change solves, who benefits from it, and the concrete outcome it produces:

- App ID / change scope:
- Practical job:
- Expected outcome:

## Tests

Describe the test coverage added or updated:

- For new or modified apps, list what `tests/test_task.py` covers (including invalid inputs and leaving shipped `state/data.json` empty).
- Local validator check:
  - `python3 -IB tools/validate.py`
  - `python3 -IB -m unittest discover -s tests -p 'test_validate.py'`

## Checklist

- [ ] This change solves a practical job with a clear outcome.
- [ ] Only catalog metadata, descriptors, and clean empty initial state are included (no symlinks, extra state files, or shell-based commands).
- [ ] All actions use limited permissions (`mutationPolicy`: `none` or `propose_only`, `networkPolicy`: `disabled`, `excludeCategories` includes `credentials`).
- [ ] No personal, employer, student, customer, or credential data appears anywhere in the diff (synthetic or empty data only).
- [ ] Tests are included (`tests/test_task.py` for apps, and validator checks pass locally).
- [ ] I have the rights to contribute the code, templates, schemas, configuration, and synthetic fixtures under `AGPL-3.0-or-later`.
- [ ] I have the rights to contribute the human-readable documentation under `CC BY 4.0`.
