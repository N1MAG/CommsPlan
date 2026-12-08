---
layout: home
title: CommsPlan makes your comms plan work.
titleTemplate: false
description: CommsPlan makes your comms plan work. Know where to be, when to be there, and what to do when you get there.

hero:
  name: CommsPlan
  text: makes your comms plan work.
  tagline: Where to be. When to be there. What to do when you’re there.
  image:
    src: /commsplan-mark.png
    alt: CommsPlan application mark
  actions:
    - theme: brand
      text: See how it works
      link: /#put-your-plan-into-action
    - theme: alt
      text: Download CommsPlan
      link: https://github.com/N1MAG/CommsPlan/releases/latest
    - theme: alt
      text: Start here
      link: /start-here
---

<div class="home-shell">
  <div class="home-callout">
    <div><h2>CommsPlan 2.1.1</h2><p>Plan your operating week, coordinate your radio applications, and turn received traffic into useful reports. Version 2.1.1 also fixes saved radio and assignment loading on affected Linux installations.</p></div>
    <a href="./guide/whats-new">Explore the current release →</a>
  </div>
  <p class="home-intro">Bring your frequency plans, operating schedules, radio tools, and message intelligence together in one place. Spend less time keeping track of the pieces and more time putting your plan to work.</p>
  <p class="section-link"><a href="./downloads/CommsPlan-2.1.1-Capability-Guide.pdf" download>Download the capability guide (PDF) →</a> · Eight pages covering station setup, planning, messages, net control, and station services.</p>
  <section aria-labelledby="put-your-plan-into-action" class="home-section">
    <p class="section-kicker">From plan to action</p>
    <h2 id="put-your-plan-into-action" class="home-heading">Three questions. One connected workspace.</h2>
    <p class="home-lead">A useful comms plan helps you decide what to do next. CommsPlan keeps the answers close at hand as you operate.</p>
    <div class="task-grid">
      <a class="task-card" href="./guide/operating-picture#plans-and-scheduling">
        <span class="task-index">01</span><span class="task-arrow" aria-hidden="true">→</span>
        <h3>Where to be</h3>
        <p>Bring the right frequency, mode, group, and radio together for each part of your plan.</p>
      </a>
      <a class="task-card" href="./guide/operating-picture#plans-and-scheduling">
        <span class="task-index">02</span><span class="task-arrow" aria-hidden="true">→</span>
        <h3>When to be there</h3>
        <p>Keep daily schedules, nets, and changing conditions in view. See what’s happening now and what comes next.</p>
      </a>
      <a class="task-card" href="./guide/operating-picture#messages-and-compose">
        <span class="task-index">03</span><span class="task-arrow" aria-hidden="true">→</span>
        <h3>What to do when you’re there</h3>
        <p>Move from the plan to the task: review traffic, prepare a message, use a form, or follow your operating procedure.</p>
      </a>
    </div>
    <figure class="product-frame">
      <a href="./plan-builder.png" aria-label="Open full-size plan builder screenshot"><img src="/plan-builder.png" alt="CommsPlan 2.1 weekly plan showing seven days of HF coverage, net times, VHF check-ins, and Mesh reminders" width="1920" height="1000" loading="lazy"></a>
      <figcaption>See the whole week: daily HF coverage, scheduled nets, and local VHF or Mesh reminders, with activity details beside the plan.</figcaption>
    </figure>
    <p class="screenshot-note">Select a screenshot for a closer look. These screenshots show demonstration plans and fictional exercise traffic. JS8 signal readings are simulated. No live radio or Mesh connection was used.</p>
  </section>
  <section aria-labelledby="a-plan-you-can-use" class="home-section">
    <p class="section-kicker">Where and when</p>
    <h2 id="a-plan-you-can-use" class="home-heading">Make the plan part of your day.</h2>
    <p class="home-lead">Build a frequency plan from your daily schedule, nets, and standard operating procedures. Assign it to a radio and review how the pieces fit together. When plans change, you can see which operating windows are affected.</p>
    <p class="section-link"><a href="./guide/operating-picture#plans-and-scheduling">Explore plans and scheduling →</a></p>
    <div class="home-assurance">
      <h3>You stay in control.</h3>
      <p>Assign a reviewed Frequency Plan to follow its schedule. Holds, busy checks, and manual controls help you manage changes while you operate.</p>
    </div>
  </section>
  <section aria-labelledby="tx-coordinator" class="home-section">
    <p class="section-kicker">TX Coordinator</p>
    <h2 id="tx-coordinator" class="home-heading">Help your radio apps take turns.</h2>
    <p class="home-lead">Coordinate FLDigi, JS8, and VarAC on the same radio. During protected activity, TX Coordinator can pause supported JS8 automatic replies and hold new VarAC transmissions, helping keep one application from interrupting another.</p>
    <p>JS8 automatic-reply protection requires the supported <a href="https://github.com/avantol/Subspace-MAGTG/releases/tag/v4.1.0.524">JS8 Subspace build</a>. Each radio has its own setting; you choose when to enable coordination.</p>
    <p class="section-link"><a href="./guide/operating-picture#tx-coordinator">Set up TX Coordinator →</a></p>
  </section>
  <section aria-labelledby="js8-net-control" class="home-section">
    <p class="section-kicker">JS8 net control</p>
    <h2 id="js8-net-control" class="home-heading">Collect the information. Direct the net.</h2>
    <p class="home-lead">Scan decoded Spotter and CommStat summaries, filter stations by group, state or region, and follow up with the right station. Switch between Traffic and Compose while keeping your working context.</p>
    <figure class="product-frame">
      <a href="./js8-ncs.png" aria-label="Open full-size JS8 NCS screenshot"><img src="/js8-ncs.png" alt="CommsPlan JS8 net control with fictional exercise stations, received reports, and net-control tools" width="1470" height="895" loading="lazy"></a>
      <figcaption>Current JS8 net-control workspace reviewing fictional exercise traffic. Station summaries and report details help you choose follow-up actions; RX SNR values are simulated.</figcaption>
    </figure>
    <p class="section-link"><a href="./guide/operating-picture#js8-net-control">Explore JS8 net control →</a></p>
  </section>
  <section aria-labelledby="message-intelligence" class="home-section">
    <p class="section-kicker">Message Intelligence</p>
    <h2 id="message-intelligence" class="home-heading">See what the traffic is telling you.</h2>
    <p class="home-lead">Bring supported traffic into one inbox. Scan summaries, topics, locations, and status to find what needs attention. Build a report from received traffic, review its sources, revise and save the draft locally, then open it in Compose for a final review. Original traffic and provenance remain available.</p>
    <figure class="product-frame">
      <a href="./message-inbox.png" aria-label="Open full-size message inbox screenshot"><img src="/message-inbox.png" alt="CommsPlan 2.1 Inbox with fictional multi-source exercise traffic, condition controls, keyword matching, and compact advanced filters" width="1470" height="850" loading="lazy"></a>
      <figcaption>Find the messages that matter, then review the original before deciding what to do next.</figcaption>
    </figure>
    <p class="section-link"><a href="./guide/operating-picture#message-intelligence">Explore Message Intelligence →</a></p>
  </section>
  <section aria-labelledby="comms-unity" class="home-section">
    <p class="section-kicker">Comms Unity</p>
    <h2 id="comms-unity" class="home-heading">Bring the pieces together.</h2>
    <p class="home-lead">Your plans, radios, applications, and traffic all have a part to play. CommsPlan connects them in one workspace, so you can move from the schedule to a message to the map without losing track of the task.</p>
    <div class="capability-grid">
      <a class="capability-card" href="./guide/first-radio">
        <span class="capability-icon">YOUR STATION</span>
        <h3>Start with one radio</h3>
        <p>One radio is enough. Add more when you need them, with separate settings and schedules for each.</p>
      </a>
      <a class="capability-card" href="./guide/operating-picture#commsplan-spotter-and-commstat">
        <span class="capability-icon">YOUR TOOLS</span>
        <h3>Keep familiar tools close</h3>
        <p>Bring FLDigi, JS8Call, VarAC, and other supported applications into your workflow. Use built-in Spotter watches and forms, plus the CommStat integration, to follow useful reports.</p>
      </a>
      <a class="capability-card" href="./guide/operating-picture#offline-map">
        <span class="capability-icon">YOUR INFORMATION</span>
        <h3>Keep useful context nearby</h3>
        <p>Station data stays on your computer, and the map works offline. Source labels help you tell received traffic from imported or Internet-assisted information.</p>
      </a>
    </div>
  </section>
  <section aria-labelledby="get-started" class="home-section">
    <p class="section-kicker">Ready when you are</p>
    <h2 id="get-started" class="home-heading">Put your comms plan to work.</h2>
    <p class="home-lead">CommsPlan runs on Windows, Linux, and macOS. Choose your next step and we’ll help you get going.</p>
    <div class="task-grid">
      <a class="task-card" href="./install/">
        <span class="task-index">01</span><span class="task-arrow" aria-hidden="true">→</span>
        <h3>Install or upgrade</h3>
        <p>Find the right download and follow the steps for your computer. Upgrading? Start with a backup of your station.</p>
      </a>
      <a class="task-card" href="./guide/first-radio">
        <span class="task-index">02</span><span class="task-arrow" aria-hidden="true">→</span>
        <h3>Set up your first radio</h3>
        <p>Use the station checklist to connect your radio tools and review your first schedule.</p>
      </a>
      <a class="task-card" href="./guide/operating-picture">
        <span class="task-index">03</span><span class="task-arrow" aria-hidden="true">→</span>
        <h3>Get to know the workspace</h3>
        <p>See how plans, messages, and the map help you work through a typical operating session.</p>
      </a>
    </div>
    <p class="section-link"><a href="./guide/whats-new">See what’s new in CommsPlan 2.1.1 →</a></p>
  </section>
  <div class="home-callout">
    <div>
      <h2>Need a hand?</h2>
      <p>The support guide helps you describe what you’re seeing and gather the details needed to get help.</p>
    </div>
    <a href="./support">Get help&nbsp; →</a>
  </div>
</div>
