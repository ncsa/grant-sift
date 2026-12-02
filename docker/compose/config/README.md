Deployment config mounted into the app container. Nothing here but this file
is tracked.

- `roster.yaml` (required): copy `config/roster.example.yaml` from the repo
  root and fill it in, or point `GRANT_SIFT_ROSTER_FILE` in `.env` elsewhere.
- `staff.yaml`, `profile.yaml`, `sources.yaml` (optional): mount them with a
  `compose.override.yaml`, as in the README.
