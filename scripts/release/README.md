# Release and rollback

Every release is a commit, a tag, and an image tag that equals the commit id.
Nothing is merged to `main` to ship it, so a release is undone by pointing the
Container App back at an older image tag, or by reverting the commit.

## Release (what was done for the SMS agent)

1. Work lands on its own branch, tests green.
2. Tag the commit: `git tag -a release/sms-agent-YYYYMMDD -m "..."` and push the tag.
3. Build: run the `azure-build` workflow on that branch (`workflow_dispatch`).
   The image is pushed as `serviceringacr.azurecr.io/servicering-hvac:<commit>`.
4. Deploy: `az containerapp update -n servicering-hvac3 -g servicering-rg --image ...:<commit>`.
   Image-only update: environment variables and secrets are untouched.
5. Verify: revision `Healthy`, `/health` ok, `/ready` configured, and the
   recording flag still absent from the environment.

## Rollback (one command)

```
./scripts/release/rollback.sh                 # back to the last known good tag
./scripts/release/rollback.sh <commit>        # back to a specific image tag
```

Known good tags, newest first:

| Tag | Date | State |
| --- | --- | --- |
| `1e8f24a` | 8 Dec 2026 | verified live, healthy, rollback target |

The script re-points the image and waits for `Healthy`, then prints `/health`.
It never touches env or secrets.

## Rollback by git, if the image is fine but the code is not

```
git revert <commit>          # on the release branch
git push                     # then rebuild and deploy as in Release step 3-5
```

## What rollback does not do

- It does not migrate the database. Schema changes in `sms_chat` are additive
  (`CREATE TABLE IF NOT EXISTS`), so an older image keeps working.
- It does not delete messages, consent rows or change-log rows written by the
  newer version.
