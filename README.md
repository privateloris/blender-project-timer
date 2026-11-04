# Project Timer

Tracks work sessions in Blender, with pause detection via a sidecar file, and exports them as CSV. Add-on for Blender 4.0 or newer. Not affiliated with the Blender Foundation.

## Installation

1. Download `project_timer-1.8.1.zip` from the [latest release](https://github.com/privateloris/blender-project-timer/releases/latest).
2. In Blender: Edit > Preferences > Add-ons > Install from Disk, choose the zip, enable the add-on.

## Features

- Sidebar panel (View3D > Sidebar > Timer) showing the tracked time; toggle button in the Info header
- Manual add/subtract of time, reset
- Detected pauses can be accepted as pause or kept as work time
- CSV export and clearing of the session history


## Stored data

The timer writes a `.timer.json` file next to your `.blend` file. CSV export is a local file you
choose yourself. Nothing is sent anywhere except the optional update check described below.


## Updates

The add-on contains an updater. It is off by default: automatic checks only run if you set
"Check for updates" in the add-on preferences to Daily, Weekly or Monthly, otherwise only
when you press the check button. A check downloads `manifest.json` from this GitHub
repository (`raw.githubusercontent.com`); GitHub sees the usual connection data such as your
IP address. No project data is sent. Installing an update downloads the release zip from
GitHub and verifies its SHA-256 checksum.

## Reporting problems

Please use [GitHub Issues](https://github.com/privateloris/blender-project-timer/issues).

## License

GPL-3.0-or-later, see [LICENSE](LICENSE). Provided as is, without warranty; see sections 15
and 16 of the GPL.
