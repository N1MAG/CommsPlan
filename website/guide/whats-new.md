---
title: CommsPlan 2.1.1 and Release History
description: CommsPlan 2.1.1 Linux hotfix, 2.1 operator workflows and release history.
---

# What’s new in CommsPlan 2.1.1

[CommsPlan 2.1.1](https://github.com/N1MAG/CommsPlan/releases/tag/v2.1.1) fixes saved radios, operating models and schedule assignments failing to load with older SQLite libraries, including the library bundled with the Linux 2.1.0 package. Existing settings and drafts are preserved. No system SQLite update or radio recreation is required.

Choose the package for your platform from the [installation page](../install/), then verify its checksum and signing notice.

## What you can do in the current release

<div class="doc-badge-row">
  <span class="doc-badge">CommsPlan 2.1.1</span>
  <span class="doc-badge">Operator overview</span>
</div>

CommsPlan 2.1.1 includes the 2.1 planning, message, and station-operation workflows below. Use the [latest release](https://github.com/N1MAG/CommsPlan/releases/latest) for current packages. The Windows and macOS packages are unsigned; release notes explain operating-system trust prompts.

## Build reports from retained traffic

**Messages → Intelligence** turns a reviewed selection of received traffic into an outgoing report. Choose a UTC period, sources and report categories, then narrow the scope by keywords, geography, priority, condition or Inbox status. Save frequently used searches locally. **Build report** applies the selection; subsequent changes wait for **Refresh report**.

Read source evidence beside the draft, review receipt paths, exclude or restore sources, and add operator notes without changing the original messages. Standard and Concise styles and a planning estimate help review the full report. Save the RF report and Detailed companion locally with **Save draft**, or choose **Review in Compose** for a separate final check. Neither saving nor opening Compose sends a message.

Local VHF/UHF net-control reports become available in Inbox and Intelligence after **Save Report**. Check-in notes stay in the net log until deliberately copied, reviewed and saved as a report. Normal report scopes exclude Test/DEMO traffic by default. Missing-original notices identify genuine coverage gaps; explicitly unsupported attachments are not counted as missing report text.

## Plan the week and review procedures

Plan Builder’s Week canvas shows dated activities, source details and optional station-local reminders. Open the owning source editor to review an activity. Save the plan explicitly, then review assignments separately with **Assign to radios…**. Valid assignments follow automatically after validation, subject to holds and safety checks. Today shows upcoming work and offers a route back to its source.

SOP Builder keeps imported procedures and local revisions in a library. Review adoption before adding reminders, verify source authority before applying a received condition, and track progress for each destination. A Compose handoff prepares a draft for review.

## Find resources and review station services

Resources includes offline calling and mode frequencies, regional band-plan guidance, and selected published net meetings for all 50 states and DC. Review the publisher, geography and meeting time before choosing a frequency or copying a meeting into a plan. UTC/timezone conversion and phonetic references work offline.

BBS Publishing groups one original linked to multiple locations, with per-location publication and expiry, reusable access policies and Visitor Preview. Removing a publication preserves the original. The JS8 and FLDigi / SSB net-control workspaces keep their own operator tasks and radio context.

## Reliability and file handling

The current release includes Windows report saving at long paths, retained wording and retry after save errors, improved Preferences text-size changes, and stable Ops wrapping during resizing. Fresh unconfigured stations avoid automatic default-endpoint probes. Windows upgrades verify the installed payload and support transactional recovery.

Call Finder’s Windows imports preserve the previous usable cache if publication of a refreshed dataset fails. Inbox **Add to FLAMP Relay** preserves the original queue ID and native AMP blocks. For decoded RX files, it requires an unambiguous matching saved original in the same FLAMP instance. Missing or conflicting originals are explained without generating a new transfer. Existing relay files and received originals remain intact. Only copies created by CommsPlan in the current session can be removed. Adding a file does not transmit.

Inbox keyword sets, Any/All matching, saved searches and condition filters help narrow retained traffic. Conditions reflect supported reported evidence and explicit file priority, rather than an invented status for an unknown source.

## Downloads

Choose Windows, Linux, Apple Silicon, or Intel Mac packages from the [installation guide](/install/). Check the package’s checksum and signing notice before opening it. The built-in Help covers the controls in your installed release.

## Coordinate radio applications

TX Coordinator helps FLDigi, JS8, and VarAC share a radio. Supported JS8 automatic-reply protection requires [JS8 Subspace 4.1.0.524](https://github.com/avantol/Subspace-MAGTG/releases/tag/v4.1.0.524). See [TX Coordinator setup](/guide/operating-picture#tx-coordinator) for the per-radio settings.

## Future plans

Additional ARQ modem support, including Mercury, and station access from a mobile app are planned. Automatic cross-transport bridging and mesh mailbox/notification workflows are also future work. Reviewed manual forwarding remains a separate explicit operator action. Planned work can change as testing and operator feedback develop.


## Earlier releases

For previous changes and version-specific instructions, use the [release archive](https://github.com/N1MAG/CommsPlan/releases) or [changelog](https://github.com/N1MAG/CommsPlan/blob/main/CHANGELOG.md). The guides on this website describe the current release.

## Continue

- [Get started](/start-here)
- [Explore the operating workspace](/guide/operating-picture)
- [Install or upgrade](/install/)
