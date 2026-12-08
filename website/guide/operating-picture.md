---
title: Operating Picture
description: Explore CommsPlan 2.1.1 planning, TX Coordinator, Message Intelligence, Compose, FLAMP signing and relay, net control, Call Finder, Map, and Local Mesh.
---

# The CommsPlan operating picture

<div class="doc-badge-row">
  <span class="doc-badge">Message Intelligence</span>
  <span class="doc-badge">Plans and schedules</span>
  <span class="doc-badge">Messages and Map</span>
</div>

**Where to be. When to be there. What to do when you’re there.** CommsPlan
keeps those three questions connected. Your radio and schedule stay in view
while you review traffic, prepare a message, or explore the map. One radio is
enough, and each additional radio can have its own tools and schedule.

This guide describes CommsPlan 2.1.1. Download the current package from
[GitHub Releases](https://github.com/N1MAG/CommsPlan/releases/latest), and open
**Help** inside CommsPlan for the complete control reference.

*Screenshots show demonstration plans and fictional exercise messages. JS8 signal
readings are simulated; no live radio or Mesh connection was used.*

## Where, when, and what

- **Where:** Your frequency plan brings frequencies, modes, groups, and radios together.
- **When:** Daily schedules and nets tell you what’s current and what comes next.
- **What:** Messages, forms, and operating procedures help you put the plan into action.

This is Comms Unity in practice: moving between your plan, your tools, and
incoming information in one workspace.

## Station setup and radio services

Start with **Station Setup**, your checklist for station details, radio tools,
connections, and schedules. Each radio keeps its own settings, so adding a
second radio does not mix up the first radio’s tools or plan.

**Launch Control** lets you choose which applications to monitor, which to start
automatically, and which to start yourself. CommsPlan checks each radio’s tools
separately to help you see what is ready.

## TX Coordinator

TX Coordinator helps FLDigi, JS8, and VarAC take turns on a shared radio. During a
protected FLDigi net or supported receive activity, it can pause JS8 Autoreply and
hold new VarAC transmissions. The feature starts Off for each radio. Manual
transmissions made directly in companion applications still need operator coordination.

### JS8 Subspace dependency

For JS8 automatic-reply protection, use
[JS8 Subspace 4.1.0.524 — supported build and downloads](https://github.com/avantol/Subspace-MAGTG/releases/tag/v4.1.0.524).
Its native Autoreply controls let CommsPlan pause and restore automatic replies.
Selecting JS8 in CommsPlan does not install Subspace. Basic JS8 messaging and
VarAC coordination have separate readiness requirements.

### Enable coordination for a radio

1. In **Configuration → Radios**, put the transceiver in use and verify its FLRig
   or rigctld connection and PTT readback. In **Software Administration**, verify
   the configured endpoints for whichever applications participate in coordination.
   Use separate endpoints for independent radio instances.
2. Open **Configuration → Main → Preferences**. In **TX Coordination**, select
   the **Radio**, then enable **TX Coordination**. Repeat for each radio you
   want coordinated.
3. Choose **Set up VarAC hold** if that radio also uses VarAC coordination.
   Review the reported status before relying on a hold. Open **Help** inside
   CommsPlan for the complete TX Coordination and VarAC setup reference.

CommsPlan shows coordination readiness for the selected radio. If it reports
**Partial** or another issue, read the reason and review that application’s
connection and supported build before relying on its protection.

## Import frequencies and build a Local Comms Group

Use **Resources → Frequencies → Frequency Catalog** for reusable channel and frequency
references. To bring in radio programming exports:

1. Choose **Import radio files…**, then **Choose CSV/TSV files…**. CHIRP,
   RepeaterBook native and BTECH layouts are recognized, along with common generic
   header names. Export a CSV/TSV from your programming tool first; binary radio
   images, XLS/XLSX workbooks and radio programming JSON are not supported.
2. Choose the intended **Service**. CommsPlan does not determine the service from
   frequency alone. For different services or generic layouts, import separate
   batches so the service and mapping apply to the intended files.
3. Review the detected format and records. Valid records start checked; uncheck
   entries you do not want. **Select all** and **Clear selection** operate on valid
   records. Rows with errors cannot be imported; inspect warnings before continuing.
4. For unfamiliar generic headers, open **Column mapping…**, map receive/transmit
   frequency, channel name, mode or comment, and choose MHz or Hz. **Review mapping**
   rebuilds the preview. The mapping applies across the selected generic files;
   an ambiguous column needs an explicit choice rather than a guess.
5. Check the channel name in the table, then open **Selected record details** for
   RX/TX, mode, tones, bandwidth, diagnostics and original source fields such as
   offset or notes when supplied. Choose **Import N records**.
   Exact normalized duplicates are skipped without overwriting existing edits.
   Export formats with different content may remain separate entries even on the
   same receive frequency.

One batch supports up to 20 files, 10 MiB per file and 2,000 preview records.
For larger exports, split the data into smaller files/batches. Imported records
become station-owned catalog references. Missing or disabled transmit settings
remain explicit; do not assume that an RX-only entry is simplex.

The **Import / Export** tab supports CommsPlan's catalog-exchange JSON. It is a
separate workflow from radio CSV/TSV import and does not accept arbitrary radio
programming JSON.

### Add catalog entries to a new or existing group

Open **Configuration → Main → Local Comms Groups**. Choose **Add Configuration**, type the destination
in the editor's **Group** field, then choose **Add from catalog…**. You can name a
new group here without first saving a manual frequency or enabling the group.
For an existing group, confirm that the editor names the intended destination.

Type to filter, narrow by service, and check the frequencies you want. This
picker starts with no entries checked. Selections remain available across pages
and searches; check the total and group in **Add N frequencies to [group]** before
adding. **Already added** entries cannot be added again to the same group. The
same catalog entry can be used by another group. Cancel leaves the group unchanged.

Each added configuration keeps a saved programming reference, including channel
name and the available frequency, tone and mode details. Later catalog changes do
not replace it automatically. Select the saved group and choose **Review catalog
changes…** to compare the saved and current versions, then explicitly accept the
updates you want. Missing or retired sources retain the saved reference.

Editing group or notes preserves the catalog link. Manually changing Resource,
Mode or Target makes that configuration a local copy, detached from later catalog
updates. Removing a group configuration leaves its catalog record available.
Catalog **Used by** counts do not include Local Comms Group references; the group
keeps its saved programming version even if the catalog source is removed.

### Use the reference in a Local SOP

In a Local SOP action, select the local group. On **What**, choose an **Assigned
frequency**, then **Insert frequency reference** to append its readable programming
details to Procedure. Review the text and choose **Use action**, then save the SOP
through its normal workflow. Group or catalog changes do not silently rewrite
Procedure text already saved in an SOP.

Local Comms Groups are reusable references for SOP local-net reminders. **Local
Nets** is the separate timed-reminder workflow. Importing frequencies, adding them
to a group or inserting a reference does not program a radio, tune, transmit or
start scheduler automation. The saved name, RX/TX and tone details remain useful
when an operator needs to program a radio manually.

## Software discovery and shared message folders

In **Configuration → Software**, choose the radio, software family and component
before using **Find**. **Find again…** refreshes the search; review the suggested
application and paths before applying them. JS8Call installation choices and
native-profile choices are separate, so finding an executable does not require a
profile to have been discovered. An installation path is not proof of API readiness.

Fast Light components have their own discovery results. Message Folders uses
folder controls rather than an application search. You may intentionally share
message/ICS, templates, log/check-in or RX/TX data folders across radios; these
choices do not block configuration. Independently controlled applications still
need the correct native settings identity and endpoints. Review shared folders
so operators understand which messages and files are common to those radios.

If an unfinished edit prevents switching components, use **Save** or **Cancel**
in that editor first. The selected task and visible editor remain together.

## Message Intelligence

<a id="message-intelligence"></a>

Message Intelligence helps you see what the traffic is telling you. It brings
supported messages into one inbox and adds summaries, topics, locations, status,
and cues that help you find what needs attention. Open the original message to
check the details and where it came from before deciding what to do next.

Messages can come from JS8Call, CommsPlan Spotter, CommStat, FLMsg, FLAmp,
VarAC, BBS, MeshCore, and Meshtastic. Source labels help you distinguish received
traffic from imported or Internet-assisted information. A summary keeps the
original message available; an imported report does not mean your radio heard it.

![CommsPlan 2.1 Message Inbox showing condition and keyword controls, compact advanced filters, and fictional multi-source traffic](/message-inbox.png)

*Demonstration inbox: the displayed traffic is fictional exercise data with
scrambled identities and no private operator messages.*

## CommsPlan Spotter and CommStat

<a id="commsplan-spotter-and-commstat"></a>

Use the built-in **CommsPlan Spotter** to watch for information of interest,
manage forms, and set up permitted responses to JS8 traffic. Its Forms Library
is shared with Compose and Net Control. Preview a form before importing it;
you can start with the bundled forms and add your own later.

The optional **JS8Spotter** companion is a separate application. You can launch
it from CommsPlan or import selected data. Imported information stays labeled
so you know where it came from.

**CommStat** is also a separate companion. Supported reports can appear in the
same inbox with their status and source information. An Internet-assisted or
imported report is not evidence that your radio heard it. Use Compose for
supported CommStat radio messages; other CommStat actions stay in CommStat.

## JS8 net control

NCS brings received Spotter forms, CommStat reports and substantive net traffic
into station intelligence. Scan decoded summaries and topics, filter callsigns
by group, state or FEMA region, then View the underlying traffic. Exclude and
Restore affect the local net view while preserving source messages. Relevant
relayed reports are included with the original author and relay station shown in
Details. Generic SNR?, QUERY MSGS and HEARING exchanges are filtered; substantive
messages that merely mention those terms remain available.

**RX SNR** beside Callsign is the latest retained local receive reading in dB.
Its tooltip gives the transmitting station and observation time when available.
For a relayed report, **via [relay]** means relay-to-your-receiver quality, not the
original author's direct signal. A dash means no valid reading was reported for
that link; a retained reading is not proof of current reachability.

![JS8 NCS station intelligence with fictional regional exercise traffic](/js8-ncs.png)

*Demonstration net-control workspace with fictional station labels, exercise
reports, and simulated RX SNR values.*

Choose Expect forms and group/station targets as the net develops. Compose
switches back to Traffic without losing the draft. A separate saved-message
library holds repeatable announcements across nets. Sent activity records the
exact destination and submission outcome; JS8Call submission is not proof of RF
transmission or delivery. The listening status retains the latest send outcome.
If a send is blocked or uncertain, inspect its reason and JS8Call before retrying;
if requested, deselect the existing target in JS8Call. CP requires a verified
clear before sending the newly addressed message and does not retry automatically.
A net retains its radio/application source from Start; after repairing a wrong
source configuration, save/end the old session and start a new one.

Spotter Forms uses direct mapping checkboxes, **Use for nets** and optional group
relevance. These guide form tools without requiring a particular incoming form
before a station may participate. Ops **Prepare net** opens the exact occurrence,
radio and service for review; it does not tune, transmit or start the net.

## Plans and scheduling

<a id="plans-and-scheduling"></a>

Plan Builder brings your **HF Daily** schedule, **HF Nets**, and **SOP**
(standard operating procedure) layers into a named frequency plan. Assign a
plan to a radio after reviewing its operating windows. A valid assignment follows automatically after validation; Pause/Resume and source choices keep you in control.

Use HF Daily for your regular schedule and HF Nets for net times. SOP layers
let you plan for changing operating conditions. Ops Center shows the current
window and what comes next. Holds, busy checks, and manual controls help you
manage changes while you operate.

![CommsPlan 2.1 weekly schedule showing daily HF coverage, net overlays, local VHF check-ins, and Mesh reminders](/plan-builder.png)

*Demonstration weekly plan in CommsPlan 2.1. Seven day columns bring HF coverage,
net overlays, and local station activities together. Select an activity to see
where, when, what, and its source. Local VHF and Mesh activities are reminders;
they do not automatically tune or transmit. All names and operating data are fabricated.*

Use **Plan View → Week canvas** for the weekly picture. The detailed table views
and HF Daily source editor remain available when you need to review individual
source rows.

### Share schedules and find common operating times

Use **HF Daily → Import/Export** to exchange daily schedules, or **HF Nets →
Export Net Schedule** to share net times. In **HF Peer Scheds**, import another
operator’s schedule or enter rows manually. Review overlaps with your station’s
plan and use **Peer Sched Now** on the Map to see who is scheduled to be active.
Schedules and SOP timing are stored in UTC, with Local/UTC display choices.

### Today and SOP Builder

**Today** brings upcoming work and station-local reminders together. Select an
item to review its source. **SOP Builder** helps turn operating procedures into
reusable HF and Local actions, with instructions, timing, and destinations.
Review an imported procedure, save your revision, and explicitly register the
reminders you want. Record work as it is prepared or performed for each
destination; opening Compose prepares a message without marking the work done.

## Message Intelligence report review

Open **Messages → Intelligence**. Choose the received period in UTC and the source, report category, location, condition, priority, and keyword filters you need. Select **Build report**; later filter changes stay staged until **Refresh report**.

Review the included sources beside the outgoing report, exclude or restore sources deliberately, and keep evidence references when editing. **Save draft** stores the RF report and Detailed companion locally. A save error retains the wording for retry. **Review in Compose** prepares a separate final review; sending remains an explicit action.

Local VHF/UHF check-in notes become report sources only after you review and choose **Save Report**. Notes retained in the net log alone do not become intelligence reports.

## Messages and Compose

<a id="messages-and-compose"></a>

Use **Messages** to review incoming traffic and **Compose** to prepare an
outgoing message. Filter by source, age, group, or topic, or search for a word
or callsign. Open a message to see its original content and useful context.

Choose a Compose mode for **FLMsg / FLAmp**, **JS8Call**, **CommsPlan Spotter**,
**CommStat RF**, or **Local Mesh**. Prepare a form, a text message, or a
CommStat status report for the selected radio or connection. For FLMsg / FLAmp,
choose the form family, template, priority, destination, and report title, then
stage the files for the companion application.

Use **Copy to VarAC → Outbox** for a direct file transfer, or **Add to BBS** to
make a file available through the managed BBS library. The **BBS** workspace
lets you organize files into locations, review access, and preview what a visitor
will see in the selected radio’s live VarAC BBS folder.

Opening Compose does not send anything. Review the radio, recipient, and
message before choosing the final action.

### Sign and verify FLAMP files

Select **Sign FLAmp Copy** when staging a signed copy from Compose. With an
FLMsg-only destination selected, this changes the destination to **Both**, so
the signed FLAmp copy is included. Manage your signing identity and received-file
verification under **Configuration → Main → Message Auth (Key/Hash)**.

In the Inbox, the authentication symbol shows the available verification result.
Open the message to review the details. A valid signature checks the file’s
authentication; it does not establish that its contents are accurate.

### Make a received FLAMP transfer available for relay

Select a FLAMP item in the Inbox and choose **Add to Relay**. CommsPlan uses the
original saved FLAMP relay data, preserving its queue ID and native blocks.
For a decoded RX file, it looks for an unambiguous matching saved transfer in
the same FLAMP instance. It leaves the received original intact.

In FLAMP, use **File → Load Relay Files** to restore the transfer. If its native
relay data has not been saved, use **File → Save Relay Files** while the original
transfer remains in FLAMP’s Receive queue, then try Add to Relay again. Adding
a file makes it available for relay; transmission is a separate FLAMP action.

## Map and Call Finder

<a id="offline-map"></a>

The map works with bundled geography and local station data, so you can use
it without an online map account. Show stations, paths, schedules, message
locations, and available mesh-node positions. Choose layers and filters to
focus on the information you need, then select an item to check its source
and age.

**Call Finder** searches locally loaded US amateur and GMRS license records,
plus Canadian amateur records. Optional postal data can help estimate a
location. These estimates do not show where an operator is right now.
Open **Operators → Call Finder → Sources…** to load reference data from the
internet or official local files. The five sources cover US Amateur and GMRS
licenses, Canadian amateur callsigns, and US and Canadian postal grid points.
You can update one source or choose **Update all**; imports run one at a time.
A failed or cancelled replacement keeps the previous usable data available.

Search and inspect a result, then choose **Add to Operators…** when you want
to review and save an entry in your HF or Local Callsigns roster. Searching a
reference dataset alone does not add an operator.

Use the map to support your decisions. A marker or path does not guarantee
that a station is reachable or that a message will be delivered.

## Local Mesh

Connect a supported **MeshCore** or **Meshtastic** device to bring local mesh
text into Messages and available node positions onto the map. Mesh devices
work alongside your HF radios, with their own connection settings.

Sending is off by default. After setting up and connecting a device, enable
**Allow Send**, review the channel policy or choose a known direct node, and
open **Messages → Compose → Local Mesh**. Review the message and destination
before confirming the send.

See [Connect Local Mesh](/integrations/mesh) for pairing and connection help.

## Continue

- [Configure your first radio](/guide/first-radio)
- [Install or upgrade CommsPlan](/install/)
- [Connect Local Mesh](/integrations/mesh)
- [Support and diagnostics](/support)

## Group tuning and Subspace awareness

Each Operating Group frequency configuration can request **Auto-Tune on QSY**.
Manual QSY uses that exact configuration’s current saved choice. Antenna tuning
requires FLRig and a supported radio; it is separate from dial changes and can
key the transmitter. The in-app Help explains the sequence and safety checks.

Subspace reported-hearing context supports Map review without claiming a live
connection. Received-file monitoring provides captured text review, export and
source management; discovering a file does not certify its sender or a completed
transfer.
