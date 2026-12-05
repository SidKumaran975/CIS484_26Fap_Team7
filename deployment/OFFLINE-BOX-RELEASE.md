# Complete offline box release

This release includes the GPU loader/portal changes and the schema 10 migration.
It supersedes the earlier GPU-only installation procedure. A Git bundle contains
committed source, not databases, accounts, private media or virtual environments.

`offline_box_release.py` is invoked by numbered shell wrappers in the prepared
transfer package. It targets team7's existing nested checkout, `.venv-main`,
`start-ubuntu.sh`, and ports 8400/8401. It does not select or stop the unrelated
`app.web_exam_api` process on port 8000, even if its working directory overlaps.
There are no sudo commands, network package installs, account seeds or DB resets.

1. Verify/upload the complete package with its Windows scripts.
2. `01-check.sh` validates checksums, the existing venv/GPU and Git state, stages
   the bundle, and upgrades a copy of the actual server DB. All original logical
   question values and exam associations must survive the rehearsal. Live code
   and the live DB remain unchanged. Git's offline tracking ref is updated.
3. `02-install.sh` repeats preflight, stops only positively identified application
   processes in this checkout, and refuses other listeners on 8400/8401. It saves
   a consistent SQLite backup, the previous commit, server diff/launcher, package
   inventory and a project archive outside the checkout. It installs only absent
   CUDA packages from local wheels, retaining compatible existing CUDA 12/cuDNN 9
   libraries, then runs a forced local CUDA decode before merging source.
4. The installer fast-forwards source, upgrades the server's own DB in place,
   verifies schema 10, all questions, integrity and foreign keys, and records
   `INSTALL-RESULT.json`. The server launcher is checked byte-for-byte against
   its backup. It does not copy the laptop's DB or local test users to the box.
5. `03-start.sh` launches the existing server script with the confirmed STT
   interpreter, offline Whisper model and GPU settings. `04-status.sh` checks
   the release commit, normalized DB and both portals, including CUDA as reported
   by the running student app. `05-stop.sh` stops only this project.

Unknown tracked server edits, divergent commits, ambiguous startup DB config,
untracked files that would be overwritten, incompatible installed CUDA libraries,
preexisting DB corruption, or any failed rehearsal stop deployment for review.
The known old student-page port substitutions are backed up and replaced by the
new server-configured port behavior. `start-ubuntu.sh` and runtime data stay put.

Stop services before deployment. If interrupted, reconnect, inspect the saved
logs and install report, and rerun preflight before deciding the next action.
Schema changes are backed up and transactional within each schema migration.
Code and all earlier schema versions are not one distributed transaction: if a
later step fails, keep the app stopped and retain the matching code/DB backups.
Restoring an old DB after new server activity can lose that activity; do not
restore or reset it blindly.

The package includes only the two CUDA repair wheels and default Whisper model.
It reuses the server's existing Python packages, NVIDIA driver, Ollama/XTTS/
Wav2Lip models, voice/photo assets, storage configuration and accounts. Full exam
behavior still needs verification on the actual server after startup.
