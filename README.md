<p align="center">
  <img src="assets/CommsPlan_logo.png" alt="CommsPlan logo" width="150">
</p>

# CommsPlan

**Helping radio operators turn station capability into practical communications plans—for themselves, their families, and their communities.**

## Purpose and contributing

CommsPlan helps radio operators build practical communications plans and put them into action. It brings planning and station operation together, helping operators make better use of radio communications to support themselves, their families, and their communities.

I welcome contributors who share that purpose. Forking CommsPlan to prepare a pull request is welcome. For substantial ideas, please open an issue first so we can discuss the approach and develop useful improvements together. Bringing those changes back into CommsPlan helps keep improvements, operating experience, and maintenance effort available to everyone.

AI makes it easier for more people to turn ideas into software. Turning those ideas into dependable tools still requires thoughtful design, testing at real stations, clear documentation, and ongoing maintenance. CommsPlan welcomes AI-assisted contributions with that same commitment to quality and practical value.

You don’t need to be a developer to contribute. Report a problem, suggest a better workflow, test a release, improve the documentation, or share what you’ve learned on the air. Every contribution can help make CommsPlan more useful to the amateur radio community.

For feedback, [report a problem or suggest an improvement](https://github.com/N1MAG/CommsPlan/issues/new/choose). For code, documentation, and testing contributions, read [Contributing to CommsPlan](CONTRIBUTING.md).

## Working with CommsPlan

**Where to be. When to be there. What to do when you’re there.**

CommsPlan is an amateur-radio station workspace for frequency plans, net
operations and message review. Start with one radio, or manage separate plans,
applications and operating settings for several radios.

CommsPlan works with FLRig, FLDigi, FLMsg, FLAmp, JS8, VarAC, VARA,
MeshCore and Meshtastic. Each companion keeps its own controls.

<p align="center">
  <img src="docs/images/readme-2.0/ops-center.png" alt="CommsPlan Ops Center showing multi-radio activity, schedules, traffic, and operational awareness">
</p>

*Screenshots show a demonstration station with scrambled identities and fictional
exercise messages. Radio readbacks and green Mesh connection status are simulated
for illustration; no live radio or Mesh connection was used. Detail images show
the individual workspaces.*

## CommsPlan 2.1.0 overview

- **Call Finder imports:** corrected Windows reference-cache publication for all five source datasets while retaining the previous cache on failure.
- **Inbox FLAMP Relay:** make original saved FLAMP relay data available while preserving its queue ID and native AMP blocks. Decoded RX files require an unambiguous matching saved original; missing or conflicting data is explained without creating a replacement transfer. Originals remain intact, and adding a file does not transmit.

- **TX Coordinator** helps applications share a radio, including JS8 Autoreply protection with a supported Subspace build. [Requirements and setup](#tx-coordinator)
- **Message Intelligence** builds reports from filtered received traffic.
  Review the source evidence, revise the draft and open it in Compose for a
  final check. [Message Intelligence guide](https://n1mag.github.io/CommsPlan/guide/operating-picture#message-intelligence-report-review)
- **Plan Builder and Today** show your operating week and upcoming work,
  including optional station-local reminders. Review radio assignments after
  saving a plan. [Plans and scheduling](https://n1mag.github.io/CommsPlan/guide/operating-picture#plans-and-scheduling)
- **SOP Builder** lets you review imported procedures, save a local revision,
  adopt it for reminders and track work for each destination.
  Open **Help** inside CommsPlan and find **SOP Builder** for the full reference.
- **Resources** includes published calling and mode frequencies and regional
  band-plan guidance. The Net Directory has selected meetings for all 50
  states and DC. Review the publisher and geographic scope before choosing a
  frequency or using a meeting in a plan. The timezone and phonetic tools work
  offline.
  [Resources and station services overview](https://n1mag.github.io/CommsPlan/guide/whats-new#find-resources-and-review-station-services). Open **Help** inside CommsPlan for the Frequency Catalog, Net Directory, and reference-tool details.
- **BBS and net control** support reusable location access policies, a caller
  preview, and separate operator workspaces for JS8 and FLDigi / SSB.
  [JS8 net control overview](https://n1mag.github.io/CommsPlan/guide/operating-picture#js8-net-control). Open **Help** inside CommsPlan for BBS and FLDigi / SSB net-control details.

## One operating picture for the station

CommsPlan connects the station's setup and operating surfaces so the operator
can move from configuration to a live, explainable operating picture:

- **Main and Radios:** define the station identity, operating groups, policies,
  and software once, then give each radio its own application identity, profile,
  ports, paths, message locations, plan assignment, and launch behavior.
- **Message Intelligence:** normalize supported traffic into source-aware
  summaries, topics, locations, status, and attention cues while preserving the
  original message and its receive or import provenance.
- **CommsPlan Spotter and CommStat:** use CommsPlan's built-in Spotter service to
  review Spotter forms and CommStat reports in the same station evidence model,
  with source and transport context kept visible.
  CommStat-derived or Internet-assisted evidence is not presented as proof that
  the selected radio heard it locally.
- **Plans and scheduling:** build reusable Frequency Plans from HF Daily, HF
  Nets, and SOP layers, assign them to radios, and review the resulting windows
  in Ops Center before guarded scheduler actions occur.
- **Messages and Compose:** review JS8, Spotter, CommStat, FLMsg, FLAmp,
  VarAC, Mesh, and BBS traffic in one inbox, then stage supported outbound forms,
  files, messages, and local-mesh traffic from one workspace.
- **Map and mesh:** use the offline map for station, regional, path, traffic,
  schedule, and mesh-node context. MeshCore and Meshtastic are station services
  that can contribute received text and positions without becoming HF radio
  profiles.
- **Station services:** monitor readiness and launch behavior per radio, and
  manage Net Control, Spotter watches and Expect policies, VarAC BBS
  publication, and FLAmp queues with explicit access and safety controls.

## HF Digital Tri-Mode

HF Digital Tri-Mode combines three complementary families of amateur-radio
software:

- **Fast Light:** FLRig provides radio control, FLDigi supports digital-mode
  operation, and FLMsg and FLAmp support structured messages and file transfer.
- **JS8:** provides weak-signal keyboard messaging, store-and-forward
  capabilities, and relay communication using JS8.
- **VarAC and VARA:** provide chat, messaging, file transfer, BBS, and related
  services.

CommsPlan helps bring these independently useful applications together as a
coordinated station. It can discover and configure application instances,
maintain separate identities for multiple radios, manage paths and endpoints,
monitor readiness, control application launching, associate schedules with
radios, and collect supported traffic into a common station message library.

For multi-radio stations, CommsPlan keeps each radio's application profiles,
ports, message locations, and launch identities distinct. Station-level
services such as CommsPlan Spotter, FLAmp Q, CommStat, and the CommsPlan BBS can
then work with received traffic according to the operator's configured access
and publication policies.

## TX Coordinator

TX Coordinator helps FLDigi, JS8, and VarAC take turns on the same radio. During
a protected FLDigi net or supported receive activity, it can pause JS8 Autoreply
and hold new VarAC transmissions. Each radio has its own coordination setting;
manual transmissions made directly in companion applications still need operator
coordination.

**JS8 dependency:** for automatic-reply protection, use
[JS8 Subspace 4.1.0.524 — supported build and downloads](https://github.com/avantol/Subspace-MAGTG/releases/tag/v4.1.0.524).
TX Coordinator needs its native Autoreply controls to pause and restore JS8's
automatic replies. Basic JS8 messaging and VarAC coordination have separate
requirements; selecting JS8 in CommsPlan does not install Subspace.

[Set up TX Coordinator](https://n1mag.github.io/CommsPlan/guide/operating-picture#tx-coordinator)
in **Configuration → Main → Preferences → TX Coordination**. Verify each radio's
application endpoints and status before relying on a hold. The feature starts Off.

<details>
<summary>Supported builds and qualification limits</summary>

CommsPlan 2.1 admits exact Autoreply builds **4.1.0.521** and **4.1.0.524**, then
verifies the connected endpoint and a correlated readback. An unavailable or
unqualified Autoreply capability shows **Partial** and leaves that switch alone.
Other connection and readiness problems show their own reason.

The .524 hold qualification used an RF-disabled Mac source build; publisher
Windows and Linux binaries still need native hold qualification. The separate,
supplementary JS8 Subspace SWR transmitter-stop path remains qualified only for
**4.1.0.521**. Open **Help** inside CommsPlan and find **TX Coordination** for the full reference.

</details>

## Station setup: Main, Radios, and Local Mesh

Main configuration holds station-wide identity, operating groups, access
policies, and defaults. Each configured radio then has an explicit identity,
operating-model and Frequency Plan assignment, application configuration,
connections, and launch policy. Guided Add Radio and Software Administration
use the same saved software identities, so review and runtime behavior stay
aligned.

Launch Control distinguishes health monitoring, launch-at-startup policy, and
manual start actions. CommsPlan attributes process and endpoint readiness to the
correct radio instance before deciding that an application is already running.

Local Mesh connects supported MeshCore and Meshtastic devices at the station
level. Received text and node positions can enter the canonical inbox and map;
qualified connections can use the guarded Local Mesh Compose path when outbound
permission is explicitly enabled. Mesh transport state remains separate from
HF radio identity and schedule assignment.

## Plan Builder and scheduling

Plan Builder combines saved HF Daily schedules, HF Net rows, and SOP condition
layers into a named Frequency Plan. Assignments remain explicit, so operators
can see which radio and plan own a scheduled window. Ops Center shows the live
effective context, while the scheduler applies guarded changes with visible
holds, busy deferral, and manual-control boundaries.

![CommsPlan 2.1 weekly plan with HF coverage, net overlays, VHF check-ins, Mesh reminders, and activity details](docs/images/readme-2.0/plan-builder.png)

The weekly view brings seven days of planned activity together. Select an activity
to review where, when, what, and its source. Local VHF and Mesh activities are
reminders; they do not automatically tune or transmit. The demonstration plan
uses fabricated names and operating data. Detailed table views remain available
for reviewing individual source rows.

## Message Intelligence, Messages, and Compose

CommsPlan projects supported traffic into one canonical station message library
with stable source identity and external references. Message Intelligence adds
message summaries, topics, locations, status and attention cues, and suggested
routing context so operators can scan the inbox and map without losing the original
message, source, radio, endpoint, or receive-path evidence.

The library can include JS8, built-in CommsPlan Spotter traffic, reviewed
JS8Spotter imports, CommStat, FLMsg, FLAmp, VarAC, BBS, MeshCore, and
Meshtastic traffic. CommStat artifacts and
JS8-delivered CommStat reports retain their status and brevity context when
available; source labels preserve the difference between RF, Internet-assisted,
and imported evidence. Compose stages only the capabilities supported by the
selected application and transport, including FLMsg/FLAmp, JS8, CommStat
RF, Spotter forms, VarAC files, and qualified Local Mesh sends.

![CommsPlan 2.1 Inbox with condition controls, keyword matching, compact filters, and fictional multi-transport exercise traffic](docs/images/readme-2.0/messages.png)

## CommsPlan Spotter and automation

CommsPlan includes a built-in **CommsPlan Spotter** workspace for station-wide
watches, JS8 Expect responses, access policies, forms, and reviewed imports.
Actual received traffic stays in Messages, where source-neutral actions can send
it to the Map, an operator record, a reply workflow, or a saved watch.

The optional external **External Spotter/JS8Spotter** companion keeps its own
installation, profile, and application identity. CommsPlan can launch a
configured external companion or import its selected data explicitly; it does
not rename that companion to CommsPlan Spotter. Built-in responses and forms
use the existing guarded JS8 path, with the selected radio, target, policy,
and payload visible before a send.

## Offline operational map

The map uses bundled geography and local station data, so it remains useful
without an Internet tile service, account, or API key. It combines known
stations, regions, paths, schedules, peer activity, Spotter and CommStat
evidence, message-derived context, and MeshCore/Meshtastic nodes or positions.
Layers and inspectors keep the source and age of evidence visible; the map is
decision support rather than a guarantee of current propagation or delivery.

![Offline operational map with station and regional context](docs/images/readme-2.0/operational-map.png)

## Offline reference and station setup tools

- **Call Finder:** search offline FCC amateur and GMRS records and Canadian
  ISED amateur records, with optional U.S. and Canadian postal-reference estimates.
  Source status, record counts, dates, and estimate provenance are visible.
  **Update all** refreshes sources one at a time; cancel stops the current
  operation and prevents the remaining sources from starting, while a failed
  or cancelled replacement keeps the previous usable snapshot. NCS lookup can
  fill the current entry draft after review without adding a check-in or sending
  anything.
- **Guided configuration:** Station Setup leads from operator and group choices
  through radio, application, operating behavior, schedule, and final review.
  Radio and software editors save their own scope, retain the last committed
  view if saving fails, and show Complete, Review, Not checked, Unsaved, or
  Optional status with a reason. Review scheduling per radio before explicitly
  enabling it; disable is available from that radio's schedule controls.
- **Forms Library:** preview selected forms or a folder, then explicitly import
  valid new forms into the station library. Existing duplicates are reported
  and skipped; merely browsing a folder does not copy its files.
- **Map references:** the map includes bundled worldwide geography for offline
  use, category and text search, and a saved starting area. Optional license
  references can be searched and displayed using postal estimates after their
  source datasets are loaded. A reference is an estimate, not evidence of a
  station's current location or activity.
- **Radio-aware services:** launch readiness and application identity stay
  associated with the selected radio. BBS configuration and routing expose
  their owning station or radio context before service actions are applied.

### Release qualification

Local 2.1.0 qualification includes four-platform package startup and 19 bounded
upgrade/recovery groups for the tested package hashes. Later Help-only package
refreshes require separate exact-byte checks; earlier results do not certify
changed packages. Installed Linux operator acceptance, native VarAC enforcement,
live SWR RF-off, live FLAmp RF delivery and sustained Mint performance remain
separate from automated package qualification.

For published releases, native package availability and automated build,
install/upgrade and startup results are reported on the release page. Those checks do not establish every
physical-radio, operating-system or display configuration. Python 3.11 is the
tested and recommended interpreter; the broader Python 3.10 through 3.13
compatibility range has not been clean-host qualified in full.

A macOS/PySide test covering Compose comment wrapping and preserving oversized
saved text reproduced a segmentation fault. The cause of an earlier low-zoom
map grid failure remains unconfirmed after it passed a follow-up run. See the
[changelog](CHANGELOG.md) for release-specific qualification and limits.

## Supported systems

Package downloads depend on the assets listed for the release you select.

| Platform | Installation options |
|---|---|
| Linux amd64 | GitHub Release `.deb`, source install, and guided installer |
| Windows 10/11 x86-64 | GitHub Release installer and source install |
| macOS 15 or later, Intel and Apple Silicon | GitHub Release disk images and source install |

Python **3.10 through 3.13** is accepted by CommsPlan; Python 3.11 is the tested and
recommended release interpreter. Companion radio applications are installed
separately and remain under the operator's control.

## Existing station data

CommsPlan upgrades preserve the established station profile and data locations
through the documented platform procedure. The application keeps its existing
storage and compatibility identities so companion applications and saved
stations continue to work. Follow the installation guide when upgrading, and
make a verified backup before the first upgrade.

## Download CommsPlan

Use the [CommsPlan release page](https://github.com/N1MAG/CommsPlan/releases/latest)
for published installers, source archives, checksums and release notes. The
release page lists available packages for each platform. Unsigned Windows and
macOS packages are identified in their filenames and release notes.

Verify downloaded files against the checksums published on the release page.

## Install or update from the public source release

Select the exact tag listed on the published release you intend to install.
Close CommsPlan and its companion applications, use the same application folder
as the existing installation, and require the final `Installation verified`
line before launching CommsPlan. A Git pull by itself is not a complete update.

For a first install, clone the public repository. For an update, open a shell in
your existing clean checkout.

```bash
git clone https://github.com/N1MAG/CommsPlan.git
cd CommsPlan
```

In Bash, including Git Bash, fetch tags and enter the selected published tag
when prompted:

```bash
git fetch origin --tags
read -r -p "Published release tag, including v: " release_tag
git switch --detach "refs/tags/$release_tag"
```

### Windows PowerShell

With Git and 64-bit Python 3.11 installed, select the published tag in PowerShell
if you did not already do so in Git Bash:

```powershell
git fetch origin --tags
$releaseTag = Read-Host "Published release tag, including v"
git switch --detach "refs/tags/$releaseTag"
```

Once checkout succeeds:

```powershell
py -3.11 install-commsplan.py
.\start-commsplan.cmd
```

### macOS

With Python 3.11 installed:

```bash
python3.11 install-commsplan.py
./start-commsplan.sh
```

### Linux

The guided installer installs required system packages where supported,
creates CommsPlan's virtual environment, and prepares the desktop launcher.
Use `setup` to verify/install the checked-out published tag for either a new
installation or an update. Use `desktop` to refresh desktop integration, including
when an older package launcher is still installed:

```bash
bash install-commsplan.sh setup
# To refresh the desktop launcher: bash install-commsplan.sh desktop
```

For a branch installation with a configured upstream, `bash install-commsplan.sh update`
fast-forwards that branch and verifies it. That command does not apply to the
detached release-tag checkout above.

Start with the [online installation and upgrade guide](https://n1mag.github.io/CommsPlan/install/).
For custom source-install paths, repair, update, and uninstall instructions, see
the [detailed source installation reference](docs/Installation.md).

## Upgrade an existing station

CommsPlan carries an existing single-radio station forward and updates an
existing 2.0 installation through the verified installer. Follow the platform
procedures and operator checks in the migration guide.
Before upgrading:

1. Close CommsPlan and affected companion applications.
2. Create and verify a restorable backup of the existing station profile.
3. Update the application using the documented platform procedure.
4. Review the proposed default-radio conversion before confirming it.
5. Verify software paths, endpoints, schedules, and Launch Control after the
   first 2.0 start.

The first frozen-package start also records guarded backup evidence before
station schema or database writes. Keep the actual backup path from
`<PROFILE_ROOT>/.commsplan-packaged-startup.json`; repeated starts of the same
version reuse that receipt after manifest checks. A fresh profile is recorded
without a backup until its databases appear, then the first data-bearing start
captures one. This evidence supports recovery preparation and does not by itself
qualify historical native replacement or rollback. The package-startup copy
covers the selected profile's `config` tree only; it does not include credentials,
logs, caches, or companion-application data.

The migration preserves the existing station as the default radio and brings
its schedules, messages, software settings, and operating data forward. Adding
a second radio is optional. The conversion path has automated rehearsal coverage,
but operators should treat the verified backup as mandatory and be prepared to
review or rebuild affected companion-application settings if an older station
differs from the rehearsed profile. If you are upgrading a much older
installation, use the staged upgrade path in the migration guide for your
platform and release history.

## First configuration

The recommended order is:

1. Enter the station identity and location under **Configuration**.
2. Define the operating groups used by scheduling, filtering, access policies,
   and publication rules.
3. Add or review the first radio and select the software it actually uses.
4. Review Software Administration and Launch Control for that radio.
5. Create or assign a frequency plan and schedule.
6. Open Ops Center, Messages, and Map to confirm the resulting station context.

Use the [online operating guide](https://n1mag.github.io/CommsPlan/guide/operating-picture)
for an introduction to the station workflows. Open **Help** inside CommsPlan
for the full reference for each workspace, setup flow, application family, and
recovery action.

## Data, privacy, and diagnostics

- CommsPlan stores its settings and operational data locally.
- The native map is designed to remain useful offline.
- External network services are used only by features the operator enables.
- Companion-app paths and credentials remain on the local station.
- OS credential storage is used for supported saved passphrases when a keyring
  backend is available; CommsPlan does not fall back to plaintext storage.

When reporting a problem, include the operating system, CommsPlan version, affected
radio/application, reproduction steps, and the relevant application logs.
Review every attachment for callsigns, message contents, access codes, local
paths, and other information you do not want to share. Database files are not
normally needed unless support specifically requests them.

The main CommsPlan logs are located in the configured profile root:

- the application log
- `perf_metrics.log`
- performance or UI-hang evidence files, when present

## Documentation

- [CommsPlan documentation website](https://n1mag.github.io/CommsPlan/)
- [Operating guide](https://n1mag.github.io/CommsPlan/guide/operating-picture)
- [Installation and update guide](https://n1mag.github.io/CommsPlan/install/)
- Full offline reference: open **Help** inside CommsPlan.
- [Changelog](CHANGELOG.md)
- [Security and support](SECURITY.md)
- [Credits](CREDITS.md)

## Dedication and continued development

Dedicated to my Dad (SK), a U.S. Navy Radioman who learned HF Digital Tri-Mode
at age 86.

If CommsPlan benefits your station, please consider supporting its continued
development. There's more to come.

[buymeacoffee.com/n1mag](https://buymeacoffee.com/n1mag)

## License

CommsPlan is licensed under the GNU General Public License v3. See
[LICENSE.md](LICENSE.md).
