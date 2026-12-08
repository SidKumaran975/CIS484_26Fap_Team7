# Offline server migration helpers

These are the normal-user migration helpers used with the Windows-to-Ubuntu
deployment guide. They reuse the server's existing Python environments and models;
they do not install a blank OS, download packages, or migrate the old database.

Layout after cloning a transferred capstone.bundle:

    installation-root/
      capstone.bundle
      app/                         # Git clone of the complete bundle
      server-implementation/       # copy from app/server-implementation
      avatar-input/image.png       # YOUR selected portrait, transferred separately
      avatar-input/voice.wav       # YOUR selected reference voice, transferred separately
      runtime.env                  # private paths entered from secrets.txt

From a NEW installation root, after cloning app, run:

    cp -R app/server-implementation ./server-implementation

Create runtime.env and server-implementation/site.env using the private settings
in secrets.txt. Do not put those files, avatar assets, model weights, or passwords
in Git. Then run in this order from the installation root:

    bash server-implementation/start-ollama.sh
    bash server-implementation/prepare.sh
    bash server-implementation/test-media.sh
    bash server-implementation/start.sh

Keep the foreground start terminal open. In another SSH session run check.sh.
The established ports are 18400 (student) and 18401 (faculty), localhost only.
If occupied, inspect/reuse the healthy installation or stop your own foreground
copy with Ctrl+C; never kill another deployment to force this one to start.
Use an SSH tunnel for Windows browser access. Stop the app with Ctrl+C before
running backup.sh. No optional detached supervisor is required.

Evidence: the operator's December 7, 2026 server output confirmed local model,
speech/avatar generation and portal/schema checks for the original helper flow.
Repository packaging still requires the rubric's independent fresh-install test.
