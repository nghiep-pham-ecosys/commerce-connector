# commerce-connector

A multi-tenant connector that keeps orders and stock in step between online shops and one common model.

Status: **active** · Area: `lab` · Part of the [`nghiep-pham-ecosys`](https://github.com/nghiep-pham-ecosys) workspace.

## Quick start

```sh
mise install   # just, gitleaks and actionlint at the pinned versions (.mise.toml)
just ci        # unit tests, workflow lint and secret scan, the same as CI
```

## Layout

| Path | What |
|---|---|
| `project.yaml` | project card: name, area, status, stack, highlights, links, visibility |
| `CLAUDE.md` | agent notes; the workspace rules in `ecosys` apply |
| `.github/workflows/` | `ci` (jobs `test`, `gitleaks`, `actionlint`, aggregate `ci-result`) and `pr-title` |
| `tests/` | unit tests (`unittest`, stdlib only) |
| `.copier-answers.yml` | answers for `copier update` from `tmpl-project`; do not edit by hand |

## Contributing

See [CONTRIBUTING.md](CONTRIBUTING.md).

## Licence

Code is under the [MIT licence](LICENSE). Text, images and other media are under
[CC BY 4.0](LICENSE-content). Third-party material and its licences are listed in [NOTICE](NOTICE).
