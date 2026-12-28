# Harness phone app (Android)

A small Android app that opens the harness running on your PC. The agent, its browser, OpenClaw and your data
all stay on the PC; the phone is a window onto it, connected over [Tailscale](https://tailscale.com) (a free,
private, encrypted network between your own devices). Models are the same cloud APIs the harness already uses.

## Set up

1. Install Tailscale on the PC and on the phone (Play Store) and sign in to the same account on both.
2. On the PC: **Settings → Phone app** → turn on **Allow the phone app to connect**, then restart the harness
   (`.\run.ps1`) so it listens for the phone.
3. On the phone, open the link shown there in Chrome and tap **Download the Android app (APK)**. Allow installing
   from Chrome when Android asks.
4. Back on the PC, scan the QR code with the phone's camera and pick **Harness**, or paste the link into the app.

If the phone can't connect, check that Windows Firewall allows Python on the Tailscale network.

## Security

The harness accepts a connection only from this PC, or from your Tailscale network **with** the access key
(`core/remote.py`). The peer address comes from the TCP connection itself, so it can't be faked by a client.
**Change the access key** in Settings → Phone app signs every phone out.

## Build

```powershell
.\build.ps1
```

Needs, in `%LOCALAPPDATA%\nova-android`: a JDK 21 (`jdk-*`), Gradle 8.11 (`gradle-*`) and the Android command-line
tools (`sdk\cmdline-tools\latest`). The first build installs the Android 35 SDK packages there. The APK is
written to `..\data\phone-app\nova-harness.apk`, where Settings → Phone app offers it for download.

The release build is signed with the debug key, which is fine for installing on your own phone. Create a release
key before publishing it anywhere.
