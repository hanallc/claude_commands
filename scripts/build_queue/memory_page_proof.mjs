// Run with node scripts/build_queue/memory_page_proof.mjs [--gate] [temporary-output-folder].
// Use --gate to check the dark desktop view.
// The optional third argument names the previous page for comparison images.
// Add --queued as the fourth argument for the queued-section comparison.
// Add --console as the fourth argument for the Builds title comparison.
// Add --step-names as the fourth argument for owner-based step names.
// Add --owners as the fourth argument for machine owners and table spacing.
// Add --cloud-owner as the fourth argument for cloud worker owner images.
// Add --blocks as the fourth argument for the target block and hold images.
// Add --identity as the fourth argument for the row hover identity block images.
// Add --wait-tip as the fourth argument for the waiting step hover images.
// Add --macroute as the fourth argument for the Mac route and width images.
// Use --step-call as the third argument for the Step cell command tooltip proof.
// Use --headcount to compare the Running and Queued headers.
// Use <output-folder> --free-band to check the Waiting band and capture its wide and narrow Free bar.
// Use --build-tools as the third argument for the Build tools proof.
// Use --ci-services with a private memory.json copy for the CI service proof.
// Use --outside-queue after the output folder to check the outside command table.
// Add a published page from main to save the before image.
// Use --queue-drag with an optional baseline HTML file to compare the messages after a drop.
// Use --queue-rows to capture the dark queue card, its tooltips, and its right edge.
// Use the fourth argument to select the older page.
// Use --guest-tip after the output folder for the guest row tooltip screenshot.
// Use --waiting-reasons after the output folder to capture a row with two wait reasons.
// Use --guest-memory after the output folder for the dark chart with a guest and an AWS wait.
// It also saves unsampled-dark.png: the same card when the rows have no memory sample.
// Use --standing-orders to check the current page with real-shape rows. A fourth argument adds a rendered baseline.
// Use --machine-filter to check the Running and Waiting machine filter.

// Use --rowask to capture the rows and the New item dialog.
// Use <output-folder> --tip-design for the six dark tooltip captures.
// Use <output-folder> --running-tip to capture the running step tooltip and its row.
// Set WAITING_MACHINE_SHOT to save the waiting Machine tooltip and its row.
// Use <output-folder> --running-card-shots to capture the Running card, GPU tooltip, and preparation row.
// Use <output-folder> --running-header-shot to capture the held Running header.
// Use --handler-tip after the output folder to capture the handler tooltip.
// Use <output-folder> --aws-cost-shots to capture the approved AWS costs example.
// Add a folder with live memory.json, report.json, and memory_live.html for the Day images.
// Add --awscosts as the fourth argument for the AWS costs proof and images.
// Use --kill-shot or --kill-control as the third argument for the Kill fixture.
// Use --kill-verify-shot with an output PNG path to capture the Verify and gate rows.
// Use --kill-cell with a comma-separated cell list (A1,B2) to check each Kill cell in one browser.
// The verdict names each cell with pass or its error.
// Use --kill-both-shot with an output PNG path for the full Builds page.
// Use --kill-remote-shot with an output PNG path to capture the Running rows.
// Use <output-folder> --kill-shared-shot to capture the Kill window of a merge test and of a CI run.
// Use --step-count-shot with an output PNG path to capture the planned hold.
// Set SWAP_BEFORE_PAGE to compare the swap tooltip with the previous page.
import assert from 'node:assert/strict';
import {gunzipSync} from 'node:zlib';
import {writeSync} from 'node:fs';
import {copyFile, cp, readFile, writeFile, mkdtemp, rm, mkdir} from 'node:fs/promises';
import {createServer} from 'node:http';
import {spawn, execFileSync} from 'node:child_process';
import {once} from 'node:events';
import {inflateSync} from 'node:zlib';
import {join, dirname, resolve} from 'node:path';
import {tmpdir} from 'node:os';
import {fileURLToPath} from 'node:url';

const memoryTenths = text => text.startsWith("<") ? 1 : Math.round(parseFloat(text) * 10);

const repo = resolve(dirname(fileURLToPath(import.meta.url)), '../..');
const args = process.argv.slice(2);
const gateMode = args[0] === '--gate';
if (gateMode) args.shift();
const [callerFolder, ...comparisonArgs] = args;
const tipDesignComparison = !gateMode && comparisonArgs[0] === '--tip-design';
const awsCostShots = !gateMode && comparisonArgs[0] === '--aws-cost-shots';
const liveAwsCostSource = awsCostShots ? comparisonArgs[1] : undefined;
const approvedAwsCostShot = awsCostShots && !liveAwsCostSource;
const [previousPage, comparison] = tipDesignComparison || awsCostShots ? [] : comparisonArgs;
const requestedShot = gateMode ? undefined : process.env.MEMORY_PAGE_SHOT;
const waitingMachineShot = process.env.WAITING_MACHINE_SHOT;
const stepCallProof = previousPage === '--step-call';
const buildToolsProof = previousPage === '--build-tools';
const ciServicesProof = previousPage === '--ci-services';
const outsideQueueProof = previousPage === '--outside-queue';
const queueDragProof = previousPage === '--queue-drag';
const queueConflictProof = previousPage === '--queue-conflict';
const focusProof = previousPage === '--focus-controls';
const newItemProof = focusProof || previousPage === '--new-item-focus';
const swapFocusProof = focusProof || previousPage === '--swap-focus';
const capMotionProof = previousPage === '--cap-motion';
const freeBandProof = previousPage === '--free-band';
const parentSpaceProof = focusProof || previousPage === '--parent-space';
const queueRowsProof = previousPage === '--queue-rows';
const guestTipProof = previousPage === '--guest-tip';
const waitingReasonsProof = previousPage === '--waiting-reasons';
const runningTipProof = previousPage === '--running-tip';
const runningCardShots = previousPage === '--running-card-shots';
const runningHeaderShot = previousPage === '--running-header-shot';
const guestMemoryProof = previousPage === '--guest-memory';
const standingProof = previousPage === '--standing-orders';
const machineFilterProof = previousPage === '--machine-filter';
const handlerTipProof = previousPage === '--handler-tip';
const killShot = previousPage === '--kill-shot';
const killVerifyShot = previousPage === '--kill-verify-shot';
const killControlProof = previousPage === '--kill-control';
const killCellProof = previousPage === '--kill-cell' ? comparison.split(',') : undefined;
const killStripProof = previousPage === '--kill-strip';
const killBothShot = previousPage === '--kill-both-shot';
const killSharedShot = previousPage === '--kill-shared-shot';
const stepCountShot = previousPage === '--step-count-shot';
// List 1010: each running row kind shows Kill when its run has a stop route.
const killRemoteShot = previousPage === '--kill-remote-shot';
const killEveryRow = previousPage === '--kill-every-row' || killRemoteShot;
const killProof = killShot || killVerifyShot || killControlProof || killBothShot || killCellProof || killStripProof
  || killEveryRow || killSharedShot;
const focusedProof = stepCallProof || buildToolsProof || ciServicesProof || queueDragProof || queueConflictProof
  || queueRowsProof || guestTipProof || guestMemoryProof || runningTipProof || runningCardShots || standingProof || handlerTipProof
  || runningHeaderShot || outsideQueueProof || killProof || newItemProof || swapFocusProof
  || parentSpaceProof || capMotionProof || freeBandProof || stepCountShot || waitingReasonsProof || machineFilterProof;
const themes = gateMode ? ['dark'] : ['light','dark'];
const widths = gateMode ? [1400] : [1400,900,390];
// nate, 11-30 (List 919): the Moved column is removed from both tables.
// nate, 12-01 (List 1076): the Pid column is removed; the Kill tip names the pid.
const runningHeaders = ['Stage','Done','Dur','Step','Machine','Region','Machine','Cost','vCPU','CPU'];
const queuedHeaders = ['#','Done','Waiting','Step','Machine'];
// The Machine header shows an icon; its name is the aria-label.
const headerName = "cell => cell.getAttribute('aria-label') || cell.textContent";

function tallRunningReading(readings, waiters) {
  const base = readings.aws_costs;
  const local = base.walk.find(row => row.queued && !row.ci && typeof row.used === 'number');
  const mac = readings.mac_three.walk.find(row => row.kind === 'mac-build');
  const guest = readings.guest_gate.walk.find(row => row.guest_run);
  const scaler = readings.running_header_remote.walk.find(row => row.machine === 'claude-aws');
  const gpu = readings.running_header_remote.walk.find(row => row.machine === 'hana-gpu');
  assert.ok(local && mac && guest && scaler && gpu);
  const runs = [
    [local, 'report', 'test all', 68, 83],
    [scaler, 'linus', 'test all', 61, 72],
    [mac, 'hana', 'test affected', 53, 90],
    [local, 'handler', 'test affected', 47, 75],
    [guest, 'builds', 'test all', 42, 64],
    [scaler, 'builds', 'test affected', 37, 62],
    [local, 'panes', 'check', 34, 85, 'building'],
    [gpu, 'builds', 'hana · test', 30, 58.3],
    [mac, 'hana', 'test all', 25, 38],
    [scaler, 'linus', 'test affected', 21, 53],
    [local, 'report', 'test affected', 18, 69],
    [guest, 'builds', 'test affected', 14, 49],
    [scaler, 'builds', 'test all', 11, 26, 'building'],
    [local, 'handler', 'check', 7, 63, 'building'],
    [scaler, 'linus', 'test affected', 4, 12, 'building'],
  ];
  const walk = runs.map(([template, owner, step, minutes, percent, phase = 'testing'], index) => {
    const key = 'running-header-' + index;
    const seconds = minutes * 60;
    const row = {...template,key,run_key:key,name:owner + ': ' + step,unit:'',showrunner:owner,
      title:{unit:'',step},started_at:base.read_at - seconds,kill_ref:''};
    if (Number.isInteger(row.pid)) row.pid = 4100 + index;
    if (template === mac) return {...row,row_owner:owner,row_step:step};
    row.progress = {kind:'RowProgress',phase,unit:'tests',done:Math.round(percent),total:100,percent};
    if (template === local) {
      const used = 1 + index % 5 / 4;
      return {...row,machine:'natedev',machine_name:'natedev',used,reserved:3,counted:used + 3,vcpus:16,
        cpu_share:{now:43 + index,average:38 + index}};
    }
    if (template === guest) return row;
    const isGpu = template === gpu;
    const region = isGpu ? 'eu-west-3' : 'us-east-2';
    return {...row,machine_name:isGpu ? 'g6.2xlarge' : 'c7a.4xlarge',vcpus:isGpu ? 8 : 16,
      launch:{launch_id:region + ':' + key,elapsed_seconds:seconds},
      spot_price:{usd_per_hour:isGpu ? '0.1917' : '0.1343',source:'saved Spot price',zone:region + 'a'}};
  });
  return {...base,walk,waiters,held_places:[],outside_queue:readings.outside_queue.outside_queue,
    report_version:'running-header-proof',fresh_until:base.read_at + 60};
}

function trackLabelFits() {
  const schedule = window.setTimeout;
  const pendingLabelFits = new Set();
  window.setTimeout = (callback, delay, ...args) => {
    if (callback !== window.fitLabels) return schedule(callback, delay, ...args);
    const {promise, resolve} = Promise.withResolvers();
    pendingLabelFits.add(promise);
    return schedule((...fitArgs) => {
      try {
        callback(...fitArgs);
      } finally {
        pendingLabelFits.delete(promise);
        resolve();
      }
    }, delay, ...args);
  };
  window.waitForLabelFits = () => Promise.all(pendingLabelFits);
}

async function checkRunningHeader(navigate, evaluate, call, shotPath) {
  await call('Emulation.setEmulatedMedia', {features:[
    {name:'prefers-color-scheme',value:'dark'}, {name:'prefers-reduced-motion',value:'no-preference'},
  ]});
  await call('Emulation.setDeviceMetricsOverride', {width:1440,height:600,deviceScaleFactor:1,mobile:false});
  const {identifier} = await call('Page.addScriptToEvaluateOnNewDocument', {source:`(${trackLabelFits})()`});
  try {
    await navigate('memory_live.html');
  } finally {
    await call('Page.removeScriptToEvaluateOnNewDocument', {identifier});
  }
  const proof = async function (position) {
    document.querySelector('.legend-box').open = false;
    const paint = () => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    if (position === 'cap') {
      const {cap, room, ram, read_at} = proofData;
      const change = -8;
      const bytes = change * 1024**3;
      renderReading({...proofData, cap:cap + change, room:room + change, read_at:read_at + 1,
        ram:{...ram, cap_bytes:ram.cap_bytes + bytes, room_bytes:ram.room_bytes + bytes}});
    } else if (position === 'short') {
      renderReading({...proofData, walk:[proofData.walk[7]]});
    }
    const scroll = document.querySelector('.walk-scroll');
    const table = scroll.querySelector('table');
    const header = table.tHead;
    const rows = [...table.tBodies[0].rows].filter(row => row.dataset.tip?.startsWith('row:'));
    const gpu = rows.find(row => row.dataset.tip === 'row:running-header-7');
    const nextRow = rows[5];
    const frame = document.querySelector('.page-top');
    const waiting = table.querySelector('tr.queue-head');
    const band = () => getComputedStyle(header.querySelector('th.place'), '::before');
    const height = header.getBoundingClientRect().height;
    const tableMotion = table.parentElement.getAnimations().find(animation => !(animation instanceof CSSTransition));
    if (position === 'held') {
      const inset = parseFloat(getComputedStyle(header).top);
      scrollTo(0, scrollY + nextRow.getBoundingClientRect().top - inset - height);
      await paint();
      fitLabels();
    } else if (position === 'cap') {
      if (!tableMotion) throw new Error('The cap change did not move the table.');
      tableMotion.pause();
      tableMotion.currentTime = 150;
    } else if (position === 'short') {
      scrollTo(0, scrollY + scroll.getBoundingClientRect().top - frame.getBoundingClientRect().bottom + height + 8);
    } else if (position === 'release') {
      scrollTo(0, scrollY + waiting.getBoundingClientRect().top - frame.getBoundingClientRect().bottom - height / 2);
    } else if (position === 'waiting') {
      scrollTo(0, scrollY + waiting.getBoundingClientRect().top - frame.getBoundingClientRect().bottom);
    } else if (position === 'past') {
      scrollTo(0, scrollY + table.getBoundingClientRect().bottom + 12);
    }
    await paint();
    const box = header.getBoundingClientRect();
    const area = scroll.getBoundingClientRect();
    const middle = box.y + box.height / 2;
    return {
      width:innerWidth, dark:matchMedia('(prefers-color-scheme: dark)').matches,
      rows:rows.length, tableHeight:table.getBoundingClientRect().height,
      headerTop:box.top, headerBottom:box.bottom, headerHeight:box.height,
      firstRowBottom:rows[0].getBoundingClientRect().bottom, nextRowTop:nextRow?.getBoundingClientRect().top,
      tableBottom:table.getBoundingClientRect().bottom, frameBottom:frame.getBoundingClientRect().bottom,
      waitingTop:waiting?.getBoundingClientRect().top,
      runningHeight:(waiting?.getBoundingClientRect().top ?? table.getBoundingClientRect().bottom) - area.top,
      viewHeight:innerHeight - frame.getBoundingClientRect().bottom,
      tableTransform:getComputedStyle(table.parentElement).transform,
      headerContainerType:getComputedStyle(header).containerType,
      background:getComputedStyle(scroll.closest('.card')).backgroundColor,
      bandContent:band().content, bandHeight:parseFloat(band().height), bandBackground:band().backgroundColor,
      covered:[area.left + 1, box.left - 1, box.x + box.width / 2, area.right - 1].map(x =>
        document.elementFromPoint(x, middle)?.closest('thead') === header),
      gpu:['duration','machine-label','run-cost'].map(name => gpu.querySelector('.' + name).textContent),
    };
  };
  const inspect = position => evaluate('(' + proof.toString() + ')(' + JSON.stringify(position) + ')');
  const quietScroll = () => evaluate(`(async () => {
    await document.fonts.ready;
    await waitForLabelFits();
    const walk = document.querySelector('#walk');
    // Wait for resize observers to use the final layout.
    await new Promise(resolve => {
      const resize = new ResizeObserver(() => {
        resize.disconnect();
        resolve();
      });
      resize.observe(walk.parentElement);
    });
    const header = walk.querySelector('thead');
    const waiting = walk.querySelector('.walk-table .queue-head');
    const computedStyle = window.getComputedStyle;
    const bounds = Element.prototype.getBoundingClientRect;
    let reads = 0;
    window.getComputedStyle = function (element, ...args) {
      if (element === header || element === waiting) reads++;
      return computedStyle.call(this, element, ...args);
    };
    Element.prototype.getBoundingClientRect = function () {
      if (this === header || this === waiting) reads++;
      return bounds.call(this);
    };
    let writes = 0;
    const observer = new MutationObserver(records => { writes += records.length; });
    for (const element of [walk, header]) observer.observe(element, {attributes:true});
    const start = scrollY;
    try {
      scrollBy({top:start ? -4 : 4, behavior:'instant'});
      if (scrollY !== start) await new Promise(resolve => {
        document.addEventListener('scrollend', () => requestAnimationFrame(resolve), {once:true});
      });
      return {moved:scrollY !== start, reads, writes:writes + observer.takeRecords().length};
    } finally {
      observer.disconnect();
      window.getComputedStyle = computedStyle;
      Element.prototype.getBoundingClientRect = bounds;
    }
  })()`);
  const start = await inspect('start');
  assert.equal(start.width, 1440);
  assert.ok(start.dark && start.tableHeight > 600 && start.headerTop > start.frameBottom, JSON.stringify(start));
  assert.equal(start.rows, 15);
  assert.equal(start.bandContent, 'none');
  assert.deepEqual(start.gpu, ['30m','g6.2xlarge','$0.096']);
  if (!shotPath) assert.deepEqual(await quietScroll(), {moved:true, reads:0, writes:0});
  const held = await inspect('held');
  assert.ok(Math.abs(held.headerTop - held.frameBottom) <= 1 && held.firstRowBottom < 0, JSON.stringify(held));
  assert.ok(Math.abs(held.nextRowTop - held.headerBottom) <= 1 && held.tableBottom > held.headerBottom, JSON.stringify(held));
  assert.deepEqual(held.covered, [true,true,true,true], JSON.stringify(held));
  assert.equal(held.bandHeight, held.headerHeight);
  assert.equal(held.bandBackground, start.background);
  if (shotPath) {
    const shot = await call('Page.captureScreenshot', {format:'png',captureBeyondViewport:false});
    await writeFile(shotPath, Buffer.from(shot.data, 'base64'));
  } else {
    await evaluate(`(() => {
      const style = document.createElement('style');
      style.id = 'running-header-no-scroll-state';
      style.textContent = '#walk thead { container-type: normal !important; }';
      document.head.append(style);
    })()`);
    const fallback = await inspect('fallback');
    assert.equal(fallback.headerContainerType, 'normal');
    assert.equal(fallback.headerTop, held.headerTop);
    assert.deepEqual(fallback.covered, [true,true,true,true], JSON.stringify(fallback));
    assert.equal(fallback.bandBackground, start.background);
    await evaluate(`document.querySelector('#running-header-no-scroll-state').remove()`);
    const animated = await inspect('cap');
    assert.notEqual(animated.tableTransform, 'none');
    assert.notEqual(animated.tableTransform, 'matrix(1, 0, 0, 1, 0, 0)');
    assert.ok(Math.abs(animated.headerTop - animated.frameBottom) <= 1, JSON.stringify(animated));
    assert.deepEqual(animated.covered, [true,true,true,true], JSON.stringify(animated));
    await evaluate(`Promise.all(document.getAnimations().map(animation => {
      animation.finish();
      return animation.finished;
    }))`);
    const release = await inspect('release');
    assert.ok(release.headerTop < release.frameBottom && Math.abs(release.headerBottom - release.waitingTop) <= 1,
      JSON.stringify(release));
    const waiting = await inspect('waiting');
    assert.ok(Math.abs(waiting.waitingTop - waiting.frameBottom) <= 1
      && waiting.headerBottom <= waiting.waitingTop + 1 && waiting.tableBottom > waiting.frameBottom,
    JSON.stringify(waiting));
  }
  const past = await inspect('past');
  assert.ok(past.headerBottom <= past.tableBottom && past.tableBottom < 0, JSON.stringify(past));
  if (!shotPath) {
    assert.deepEqual(await quietScroll(), {moved:true, reads:0, writes:0});
    const short = await inspect('short');
    assert.equal(short.rows, 1);
    assert.ok(short.runningHeight < short.viewHeight && short.headerBottom < short.frameBottom
      && short.tableBottom > short.frameBottom, JSON.stringify(short));
    assert.equal(short.bandContent, 'none');
  }
}

function waitForMoveHandle(evaluate, rowId) {
  return evaluate(`new Promise((resolve, reject) => {
    const walk = document.querySelector('#walk');
    const selector = '.queue-grip[data-move-id="' + CSS.escape(${JSON.stringify(rowId)}) + '"]';
    if (walk.querySelector(selector)) return resolve(true);
    const observer = new MutationObserver(() => {
      if (!walk.querySelector(selector)) return;
      observer.disconnect();
      clearTimeout(timeout);
      resolve(true);
    });
    const timeout = setTimeout(() => {
      observer.disconnect();
      reject(new Error('The waiting row has no move handle: ' + selector));
    }, 3000);
    observer.observe(walk, {childList:true, subtree:true});
  })`);
}

// List 5826: each memory bar starts directly after the unit names, so no waiting note sets the width of the name column.
// Each note uses the free space on its row, also on a cloud row. A note that does not fit ends in an ellipsis,
// and the row hover gives its full text.
async function checkWaitingNotes(evaluate, width) {
  const orderNote = 'Took the place of its waiting run.';
  const longNote = Array(12).fill(orderNote).join(' ');
  const shown = await evaluate(`(() => {
    const served = latest;
    const sample = served.waiters.find(row => row.key === 'gate-proof-caller');
    const noted = [
      {...sample, key:'note-order', order_note:${JSON.stringify(orderNote)}},
      {...sample, key:'note-cloud', kind:'cloud', chart_status:'AWS slot', order_note:${JSON.stringify(orderNote)}},
      {...sample, key:'note-long', order_note:${JSON.stringify(longNote)}},
    ];
    latest = {...served, waiters:[...served.waiters, ...noted]};
    showWalk(latest);
    const walk = document.querySelector('#walk');
    const barStart = () => walk.querySelector('.wrow .track').getBoundingClientRect().left;
    const textBoxes = element => {
      const range = document.createRange();
      range.selectNodeContents(element);
      return [...range.getClientRects()];
    };
    const tableLeft = walk.querySelector('.walk-table').getBoundingClientRect().left;
    const notes = noted.map(({key, order_note}) => {
      const row = walk.querySelector('.wrow[data-tip="wait:' + key + '"]');
      const note = [...row.querySelectorAll('.wait-note')].find(line => line.textContent === order_note);
      const box = note.getBoundingClientRect();
      const marks = [...row.querySelectorAll('.track > *, .bar-amount')].map(mark => mark.getBoundingClientRect())
        .concat([...row.querySelectorAll('.cloud-status .amounts')].flatMap(textBoxes));
      return {key, cut:note.scrollWidth > note.clientWidth, ellipsis:getComputedStyle(note).textOverflow === 'ellipsis',
        pastNames:box.right > row.querySelector('.row-label').getBoundingClientRect().right, beforeTable:box.right <= tableLeft,
        // Two lines of text can share one pixel at their edges.
        coversMark:marks.some(mark => mark.width > 0 && mark.left < box.right && mark.right > box.left
          && mark.top < box.bottom - 1 && mark.bottom > box.top + 1),
        hoverHasText:tipText('wait:' + key, latest).join('\\n').includes(order_note)};
    });
    const withNotes = barStart();
    for (const note of walk.querySelectorAll('.row-label .wait-note')) note.remove();
    fitLabels();
    const withoutNotes = barStart();
    latest = served;
    showWalk(served);
    return {withNotes, withoutNotes, notes};
  })()`);
  const details = JSON.stringify(shown);
  assert.equal(shown.withNotes, shown.withoutNotes, `A waiting note moves the memory bars at ${width} px: ${details}`);
  assert.deepEqual(shown.notes.map(note => [note.key, note.cut]),
    [['note-order', false], ['note-cloud', false], ['note-long', true]], `A waiting note has the wrong room at ${width} px: ${details}`);
  for (const note of shown.notes) {
    assert.ok(note.pastNames, `${note.key} does not use the free space on its row at ${width} px: ${details}`);
    assert.ok(note.beforeTable && !note.coversMark, `${note.key} covers other text or a bar at ${width} px: ${details}`);
    assert.ok(note.ellipsis && note.hoverHasText, `${note.key} does not give its full text at ${width} px: ${details}`);
  }
}

// nate's standing orders for the Builds page (docs/plans/builds-page-standing-orders.md), checked at 1440 px and 900 px
// on the served reading, which has rows in the shape of the live feed. The path names the page to check.
// With a shot folder, save the Running and Queued card and a crop of the four-icon row.
async function checkStandingOrders(navigate, evaluate, call, path, shotFolder) {
  await call('Emulation.setEmulatedMedia', {features:[{name:'prefers-color-scheme',value:'dark'}]});
  for (const width of [1440, 900]) {
    await call('Emulation.setDeviceMetricsOverride', {width,height:1100,deviceScaleFactor:1,mobile:false});
    await navigate(path);
    const shown = await evaluate(`(async () => {
      // The handles draw when the page has its queue-move token.
      for (const start = Date.now(); !document.querySelector('.queue-grip') && Date.now() - start < 3000;)
        await new Promise(done => setTimeout(done, 20));
      const walk = document.querySelector('#walk');
      const card = walk.closest('.card').getBoundingClientRect();
      const center = box => (box.top + box.bottom) / 2;
      const firstLine = element => {
        const nodes = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
        for (let node = nodes.nextNode(); node; node = nodes.nextNode()) {
          if (!node.textContent.trim()) continue;
          const range = document.createRange();
          range.selectNodeContents(node);
          const line = range.getClientRects()[0];
          if (line) return line;
        }
      };
      const rows = [...walk.querySelectorAll('tbody tr[data-tip]:not(.room)')].map(table => {
        const key = table.dataset.tip;
        const [kind, id] = key.split(':');
        const data = (kind === 'row' ? latest.walk : kind === 'wait' ? latest.waiters : []).find(row => row.key === id);
        const chart = walk.querySelector('.wrow[data-tip="' + key + '"]');
        const name = chart.querySelector('.name');
        const unit = name.querySelector('[data-color-text="role.unit-director"]');
        const title = center(firstLine(name));
        const grip = table.querySelector('.queue-grip');
        return {key, kind, unit:data?.title?.unit || '', machine:data?.machine || '', targets:data?.targets || [],
          runner:data?.runner || '', why:data?.why || '', nameLeft:name.getBoundingClientRect().left,
          nameRole:name.querySelector('[data-color-text]')?.dataset.colorText || '',
          memoryBox:chart.querySelector('.track')?.childElementCount > 0,
          smallLines:[...chart.querySelectorAll('.row-label :is(.owner, .wait-note)')].filter(line => line.textContent.trim())
            .map(line => line.className),
          movable:kind === 'wait' && data?.move?.movable !== false, title:name.textContent,
          grip:!!grip, gripBox:grip ? (() => {
            const press = grip.getBoundingClientRect(), own = table.getBoundingClientRect();
            const icon = grip.querySelector('svg').getBoundingClientRect();
            return {above:own.top - press.top, below:press.bottom - own.bottom, height:press.height,
              iconOffset:center(icon) - center(firstLine(grip.parentElement))};
          })() : null,
          gripOverlap:grip ? grip.getBoundingClientRect().right > firstLine(grip.parentElement).left : false,
          owner:chart.querySelector('.owner')?.textContent || '',
          unitName:unit?.textContent || '', unitColor:unit ? getComputedStyle(unit).color : '', rowColor:getComputedStyle(chart).color,
          // A Machine icon has no text, so its box stands for its first line.
          offsets:[...table.cells].flatMap(cell => {
            const line = cell.querySelector('.machine-icon')?.getBoundingClientRect() ?? firstLine(cell);
            return line ? [[cell.className, Math.round((center(line) - title) * 10) / 10]] : [];
          }),
          icons:[...table.querySelectorAll('td.machine .machine-icon')].map(icon =>
            [icon.getAttribute('aria-label'), ['run', 'dim'].find(state => icon.classList.contains(state)) || '']),
          hover:kind === 'row' || kind === 'wait' ? tipText(key, latest).join('\\n').toLowerCase() : ''};
      });
      const four = [...walk.querySelectorAll('tr.wait td.machine')].find(cell => cell.children.length === 4);
      if (!four) throw new Error('The proof has no waiting row with four icons.');
      const fourBounds = four.getBoundingClientRect();
      const iconBoxes = [...four.children].map(icon => icon.getBoundingClientRect());
      const queueHead = walk.querySelector('.walk-table tr.queue-head').getBoundingClientRect();
      return {rows, headers:[...walk.querySelectorAll('thead th, tr.queue-head th')].map(cell => cell.textContent),
        fourFits:iconBoxes.every(box => box.top === iconBoxes[0].top && box.right <= fourBounds.right),
        fourClip:{x:card.left+scrollX,y:queueHead.top+scrollY-4,width:card.width,
          height:fourBounds.bottom-queueHead.top+8,scale:1},
        clip:{x:card.left+scrollX,y:card.top+scrollY,width:card.width,height:card.height,scale:1}};
    })()`);
    assert.ok(shown.fourFits, `The four machine icons do not fit on one line at ${width} px.`);
    if (shotFolder) {
      const shot = await call('Page.captureScreenshot', {format:'png',captureBeyondViewport:true,clip:shown.clip});
      await writeFile(join(shotFolder, `real-${width}.png`), Buffer.from(shot.data,'base64'));
      if (width === 900) {
        const crop = await call('Page.captureScreenshot', {format:'png',captureBeyondViewport:true,clip:shown.fourClip});
        await writeFile(join(shotFolder,'four-icon-dark.png'), Buffer.from(crop.data,'base64'));
      }
    }
    const kinds = new Set(shown.rows.map(row => row.kind));
    assert.ok(kinds.has('row') && kinds.has('wait'), `The real-shape rows did not all show at ${width} px.`);
    if (path !== 'before.html') assert.ok(!kinds.has('tools'), `Running shows a Build tools row at ${width} px.`);
    if (path === 'memory_live.html') {
      const alignment = await evaluate(`(() => {
        const table = document.querySelector('.walk-table table');
        const groups = [
          ['thead tr', 'tr[data-tip^="row:"]', ['done','duration','vcpus','cpu','run-cost']],
          ['tr.queue-head', 'tr.wait', ['place','done','duration']],
        ];
        const leftBefore = [];
        const mismatches = [];
        for (const [headingRow, bodyRows, columns] of groups) {
          for (const column of columns) {
            const header = table.querySelector(headingRow + ' > th.' + column);
            const cells = [...table.querySelectorAll(bodyRows + ' > td.' + column)];
            if (!header || !cells.length || [header,...cells].some(cell => getComputedStyle(cell).textAlign !== 'right'))
              mismatches.push(headingRow + ' ' + column);
            leftBefore.push(header);
            if (column === 'place') leftBefore.push(...cells);
          }
        }
        if (mismatches.length) return {mismatches};
        const fourIcons = [...table.querySelectorAll('tr.wait td.machine')]
          .find(cell => cell.querySelectorAll('.machine-icon').length === 4);
        if (!fourIcons) return {mismatches,fourIcons:false};
        const positions = () => [...table.querySelectorAll('thead th, tr.queue-head th'), fourIcons].map(cell => {
          const {left,width} = cell.getBoundingClientRect();
          return [left,width];
        });
        // List 1060: the waiting table has no vCPU column.
        const waitingVcpus = table.querySelectorAll('tr.queue-head > .vcpus, tr.wait > .vcpus, tr.held > .vcpus').length;
        const right = positions();
        for (const cell of leftBefore) cell.style.textAlign = 'left';
        fitLabels();
        const left = positions();
        for (const cell of leftBefore) cell.style.removeProperty('text-align');
        fitLabels();
        return {mismatches,fourIcons:true,waitingVcpus,right,left};
      })()`);
      assert.deepEqual(alignment.mismatches, [], `The numeric cells do not align at ${width} px.`);
      assert.ok(alignment.fourIcons, 'The proof needs a waiting row with four machine icons.');
      assert.equal(alignment.waitingVcpus, 0, `The waiting table shows a vCPU cell at ${width} px.`);
      assert.deepEqual(alignment.right, alignment.left, `Numeric alignment moves a column at ${width} px.`);
    }
    assert.deepEqual(shown.headers.filter(header => ['Unit', 'Slot'].includes(header)), [],
      `Orders 2 and 4: the table has a Unit or Slot column at ${width} px.`);
    if (path === 'memory_live.html') {
      const gateReasons = [
        ['wait:gate-proof-caller', 'mac-linux: requested by the caller · aws: requested by the caller'],
        ['wait:gate-proof-aws-off', 'aws: cloud gates are off (check the switch and lane in build_targets.conf)'],
        ['wait:gate-proof-guest-wait', 'natedev: requested by the caller · mac-linux: the target is busy · aws: requested by the caller'],
        ['row:gate-proof-running', 'mac-linux: the target is busy · aws: the daily spending limit has no room for this gate now'],
      ];
      for (const [key, reason] of gateReasons) {
        const row = shown.rows.find(row => row.key === key);
        assert.ok(row, `Missing ${key} at ${width} px.`);
        assert.equal(row.hover.split(reason).length - 1, 1, `${key} at ${width} px: ${row.hover}`);
      }
      const missingLane = await evaluate(`(() => {
        const sample = latest.waiters.find(row => row.key === 'gate-proof-aws-off');
        const row = {...sample, runs_on:'natedev', targets:['natedev'],
          why:'1 of 1 claude_commands runs on natedev',
          because:'mac-linux: busy · aws: The lane is missing. Set lanes.claude-aws.claude_commands in build_targets.conf.'};
        const probe = document.createElement('div');
        probe.style.position = 'absolute';
        probe.innerHTML = tooltipHtml('wait:' + row.key, {...latest, waiters:[row]});
        document.body.append(probe);
        const field = label => {
          const name = [...probe.querySelectorAll('dt')].find(node => node.textContent === label);
          const value = name.nextElementSibling.textContent ? name.nextElementSibling
            : name.nextElementSibling.nextElementSibling;
          const style = getComputedStyle(value);
          // nate, 12-16 (L2918): a machine shows as its icon; read each icon as [name].
          const words = value.cloneNode(true);
          words.querySelectorAll('[role=img]').forEach(icon => icon.replaceWith('[' + icon.getAttribute('aria-label') + ']'));
          return [words.textContent, style.gridColumnStart, style.gridColumnEnd];
        };
        const result = ['Waits for', 'Because', 'Details'].map(field);
        probe.remove();
        return result;
      })()`);
      assert.deepEqual(missingLane, [
        ['1 of 1 claude_commands runs on natedev', '1', '-1'],
        ['[mac-linux] busy · [aws] no lane set', '1', '-1'],
        ['lanes.claude-aws.claude_commands in build_targets.conf', '1', '-1'],
      ], `The missing AWS lane hover differs at ${width} px.`);
    }
    const word = name => new RegExp('(^|[^a-z-])' + name.toLowerCase() + '([^a-z-]|$)');
    assert.ok(shown.rows.some(row => row.smallLines.includes('wait-note')),
      `The real-shape rows show no waiting note at ${width} px.`);
    // List 5826: the handle is in the table, so the Running and Waiting titles share one left edge.
    const titleLefts = new Set(shown.rows.filter(row => ['row', 'wait'].includes(row.kind)).map(row => Math.round(row.nameLeft)));
    assert.equal(titleLefts.size, 1, `Order 9: the row titles do not line up at ${width} px: ${[...titleLefts]}`);
    for (const row of shown.rows) {
      const where = `${row.key} at ${width} px`;
      if (row.unit) {
        assert.notEqual(row.owner, '', `Order 6: ${where} has no showrunner line under its title.`);
        assert.equal(row.unitName, row.unit, `Order 2: the title of ${where} does not start with the unit name.`);
        assert.notEqual(row.unitColor, row.rowColor, `Order 2: the unit name of ${where} has no unit color.`);
      } else assert.ok(!row.title.includes(': '), `Order 2: ${where} does not start with its owner: ${row.title}`);
      if (row.runner === 'showrunner' && !row.unit) {
        assert.equal(row.nameRole, 'role.showrunner', `Order 2: the showrunner that owns ${where} has no showrunner color.`);
        // Form with a reason: the small line would repeat the owner.
        assert.equal(row.owner, '', `Form: ${where}, a showrunner's own run, has a small line.`);
      }
      // Form with a reason: a Mac-only waiting step has no memory box, because the chart shows natedev memory.
      if (row.why === 'target') assert.equal(row.memoryBox, false, `Form: ${where}, a Mac-only step, has a memory box.`);
      assert.equal(row.grip, row.movable, `Order 9: ${where} has the wrong reorder handle state.`);
      assert.equal(row.gripOverlap, false, `Order 9: the reorder handle of ${where} covers its place number.`);
      if (row.gripBox) {
        // A press in one row must not lift the row under it.
        const {above, below, height, iconOffset} = row.gripBox, box = JSON.stringify(row.gripBox);
        assert.ok(above < 0.1 && below < 0.1, `Order 9: the press area of the handle of ${where} leaves its row: ${box}`);
        assert.ok(height >= 28, `Order 9: the press area of the handle of ${where} is less than 28 px high: ${box}`);
        assert.ok(Math.abs(iconOffset) <= 2, `Order 9: the handle of ${where} is not in line with its place number: ${box}`);
      }
      assert.deepEqual(row.offsets.filter(([, offset]) => Math.abs(offset) > 2), [],
        `Order 8: a table cell of ${where} is not in line with the first line of the row title.`);
      if (row.kind === 'tools') continue;
      const machines = row.kind === 'row' ? [row.machine] : row.targets;
      assert.deepEqual(row.icons, machines.map(machine => [machine, row.kind === 'row' ? 'run' : 'dim']),
        `Orders 3 and 5: the Machine cell of ${where} does not show its machines.`);
      for (const machine of machines)
        assert.match(row.hover, word(machine), `Orders 3 and 5: the hover of ${where} does not name ${machine}.`);
    }
    if (path === 'memory_live.html') await checkWaitingNotes(evaluate, width);
  }
}

async function assertRowCenters(evaluate) {
  const rows = await evaluate(`(() => {
    const center = box => (box.top + box.bottom) / 2;
    const firstText = element => {
      const nodes = document.createTreeWalker(element, NodeFilter.SHOW_TEXT);
      for (let node = nodes.nextNode(); node; node = nodes.nextNode()) {
        if (!node.textContent.trim()) continue;
        const range = document.createRange();
        range.selectNodeContents(node);
        const line = range.getClientRects()[0];
        if (line) return line;
      }
    };
    return [...document.querySelectorAll('.walk-table tbody tr[data-tip]:not(.room)')].map(table => {
      const key = table.dataset.tip;
      const chart = document.querySelector('.wrow[data-tip="' + key + '"]');
      const track = chart.querySelector('.track');
      const held = key.startsWith('held:');
      const marks = Object.fromEntries([...table.cells].flatMap(cell => {
        const line = firstText(cell);
        return line ? [['column ' + cell.className, center(line)]] : [];
      }));
      for (const [index, bar] of [...(held ? [] : track.querySelectorAll('.b, .progress-track'))].entries()) {
        marks['bar ' + index] = center(bar.getBoundingClientRect());
      }
      marks.name = center(firstText(chart.querySelector('.name')));
      const detailTops = [...chart.querySelectorAll('.owner, .amounts')].flatMap(element => {
        const line = firstText(element);
        return line ? [line.top] : [];
      });
      return {key, track: held ? marks.name : center(track.getBoundingClientRect()), marks, detailTops};
    });
  })()`);
  assert.ok(rows.some(row => row.key.startsWith('row:')));
  assert.ok(rows.some(row => row.key.startsWith('wait:')));
  for (const row of rows) {
    for (const [label, center] of Object.entries(row.marks)) {
      assert.ok(Math.abs(center - row.track) <= 1, `${row.key} ${label} is off center: ${JSON.stringify(row)}`);
    }
    assert.ok(row.detailTops.every(top => top > row.track), `${row.key} has detail on the center line`);
  }
}

function observeFirstCapPaint() {
  window.firstCapPaint = new Promise(resolve => {
    let reads = 0;
    const fetchReading = window.fetch;
    window.fetch = (...args) => {
      if (args[0] === 'memory.json') reads++;
      return fetchReading(...args);
    };
    let chartAnimations;
    const observer = new MutationObserver(() => {
      const status = document.querySelector('[data-page-status]');
      const table = Boolean(document.querySelector('.walk-table'));
      if (!reads || (!table && status?.dataset.state !== 'Failed')) return;
      const animations = document.getAnimations();
      chartAnimations ??= animations.filter(animation => animation.animationName !== 'page-status-turn')
        .map(animation => [animation.effect.target.className, animation.transitionProperty ?? animation.animationName]);
      if (status?.dataset.state === 'Reading') return;
      observer.disconnect();
      window.fetch = fetchReading;
      resolve({reads, chartAnimations, animations:animations.length, table,
        cap:Boolean(document.querySelector('.walk-bud')), status:status?.dataset.state,
        reason:status?.querySelector('[data-status-reason]')?.textContent,
        firstClass:document.body.classList.contains('memory-first-paint')});
    });
    observer.observe(document, {childList:true, subtree:true, attributes:true, attributeFilter:['data-state']});
  });
}

async function recoverFirstCapPaint() {
  const style = document.createElement('style');
  style.textContent = '#l-room { padding-inline: 2000px; }';
  document.head.append(style);
  const label = document.querySelector('#l-room');
  const labelState = () => ({hidden:label.classList.contains('hide'), opacity:getComputedStyle(label).opacity,
    animations:label.getAnimations().map(animation => animation.transitionProperty ?? animation.animationName)});
  const before = labelState();
  let painted;
  const observer = new MutationObserver(() => { painted ??= labelState(); });
  observer.observe(label, {attributes:true, attributeFilter:['class']});
  try {
    await pageRefresh.refresh(true);
  } finally {
    observer.disconnect();
  }
  return {before, painted, table:Boolean(document.querySelector('.walk-table')),
    status:document.querySelector('[data-page-status]').dataset.state,
    firstClass:document.body.classList.contains('memory-first-paint')};
}

function capProofTools() {
  const cap = () => document.querySelector('.walk-bud');
  const row = tip => document.querySelector('.wrow[data-tip="' + CSS.escape(tip) + '"]');
  const parts = () => [
    ['walk cap', cap()], ['top cap', document.querySelector('#cap-line')],
    ['table', document.querySelector('.walk-table')],
    ...[...document.querySelectorAll('#walk .track .b')].map(bar =>
      [(bar.closest('.wrow')?.dataset.tip ?? 'room') + '/' + bar.classList[1], bar]),
  ];
  const box = element => {
    const {left, width} = element.getBoundingClientRect();
    return {left, width};
  };
  const boxes = () => Object.fromEntries(parts().map(([key, element]) => [key, box(element)]));
  const lineParts = () => [...cap().children].map(part => {
    const top = parseFloat(part.style.top);
    return [top, top + parseFloat(part.style.height)];
  });
  const frame = (animations, time) => {
    for (const animation of animations) {
      animation.pause();
      animation.currentTime = time;
    }
    return boxes();
  };
  const finish = (animations = document.getAnimations()) => Promise.all(animations.map(animation => {
    animation.finish();
    return animation.finished;
  }));
  const near = (a, b) => Math.abs(a - b) < 0.1;
  const between = (value, start, end) => value > Math.min(start, end) && value < Math.max(start, end);
  const allMatch = (first, second, names = Object.keys(second)) => names.every(key =>
    near(first[key].left, second[key].left) && near(first[key].width, second[key].width));
  const clippedBar = (old, bar) => {
    const track = bar.parentElement.getBoundingClientRect();
    const left = Math.min(track.right, Math.max(track.left, old.left));
    const right = Math.max(left, Math.min(track.right, old.left + old.width));
    return {left, width:right - left};
  };
  const clippedBoxes = previous => {
    const expected = {...previous};
    for (const [key, part] of parts()) {
      if (previous[key] && part.matches('.track .b')) expected[key] = clippedBar(previous[key], part);
    }
    return expected;
  };
  const equalParts = (first, second) => first.length === second.length &&
    first.every(([top, bottom], index) => near(top, second[index][0]) && near(bottom, second[index][1]));
  const gib = 1024**3;
  // Start with room for the cap to move beside the wider table.
  const a = {...latest, cap:latest.cap - 4, room:latest.room - 4,
    ram:{...latest.ram, cap_bytes:latest.ram.cap_bytes - 4*gib, room_bytes:latest.ram.room_bytes - 4*gib},
    waiters:latest.waiters.map((waiter, index) => index ? waiter : {...waiter, order_note:'', reason:''})};
  render(a);
  stopCapMotion();
  const style = document.createElement('style');
  const headingLeft = cap().getBoundingClientRect().left - cap().parentElement.getBoundingClientRect().left;
  const waitTip = 'wait:' + a.waiters[0].key;
  style.textContent = '.walk-chart .report-window { position: absolute; top: 32px; width: 18px;'
    + ' white-space: nowrap; overflow: hidden; left: ' + (headingLeft - 9) + 'px; }'
    + '.wrow.wait[data-tip="' + CSS.escape(waitTip) + '"] .wait-note { position: absolute; top: -50px;'
    + ' width: 24px; max-width: none; line-height: 8px; left: ' + (headingLeft - 12) + 'px; }';
  document.head.append(style);
  fitLabels();
  const b = {...a, cap:a.cap + 8, read_at:a.read_at + 1, room:a.room + 8,
    ram:{...a.ram, cap_bytes:a.ram.cap_bytes + 8*gib, room_bytes:a.ram.room_bytes + 8*gib},
    // The longer unit name widens the name column, so the tracks move with the cap. A note does not widen it (List 5826).
    waiters:[{...a.waiters[0], unit:'release-validation', order_note:'Waiting for the next step'}, ...a.waiters.slice(1)]};
  const pauseMove = async (first = a, second = b) => {
    render(first);
    await finish();
    render(second);
    const animations = document.getAnimations().filter(animation => !(animation instanceof CSSTransition));
    const middle = frame(animations, 300);
    return {animations, middle};
  };
  let resizeLabel;
  const prepareResize = async width => {
    await pauseMove();
    resizeLabel = [...document.querySelectorAll('#barwrap .lbl:not(.hide)')].find(label => label.textContent);
    const rule = document.createElement('style');
    rule.textContent = '@media (max-width: ' + width + 'px) { #' + resizeLabel.id + ' { padding-inline: 2000px; } }';
    document.head.append(rule);
    return state();
  };
  const state = () => {
    const animations = document.getAnimations();
    return {width:innerWidth, boxes:boxes(), gaps:lineParts(), count:animations.length,
      transitions:animations.filter(animation => animation instanceof CSSTransition)
        .map(animation => [animation.effect.target.id, animation.transitionProperty]),
      label:resizeLabel ? {hidden:resizeLabel.classList.contains('hide'), opacity:getComputedStyle(resizeLabel).opacity,
        transitions:getComputedStyle(resizeLabel).transitionProperty} : null,
      reduced:matchMedia('(prefers-reduced-motion: reduce)').matches};
  };
  const cancelState = () => {
    const settled = state();
    stopCapMotion();
    fitLabels();
    const final = state();
    return {...settled, final:allMatch(settled.boxes, final.boxes) && equalParts(settled.gaps, final.gaps)};
  };
  const refreshWhileReduced = () => {
    render(a);
    return document.getAnimations().length === 0;
  };
  const measure = async () => {
    const old = boxes(), oldParts = lineParts();
    render(b);
    const moves = document.getAnimations();
    const expectedStart = clippedBoxes(old);
    const start = frame(moves, 0), middle = frame(moves, 300), end = frame(moves, 600);
    const movingParts = lineParts();
    const note = row(waitTip).querySelector('.wait-note').getBoundingClientRect();
    const noteY = (note.top + note.bottom) / 2 - cap().getBoundingClientRect().top;
    const coversNote = segments => segments.some(([top, bottom]) => top <= noteY && noteY <= bottom);
    const keys = new Map(parts().map(([key, element]) => [element, key]));
    const targets = new Map(moves.map(animation => [keys.get(animation.effect.target), animation.effect]));
    await finish(moves);
    const final = boxes(), finalParts = lineParts();
    const fixed = ['walk cap', 'top cap', 'table'];
    const bars = Object.keys(final).filter(key => expectedStart[key] && key.includes('/') &&
      (expectedStart[key].width === 0 || Math.abs(final[key].left - expectedStart[key].left) >= 1 ||
        Math.abs(final[key].width - expectedStart[key].width) >= 1));
    const properties = (key, fields) => {
      const effect = targets.get(key), timing = effect?.getTiming();
      return timing?.duration === 600 && timing.easing === 'ease' &&
        effect.getKeyframes().every(({offset, computedOffset, easing, composite, ...values}) =>
          fields.length === Object.keys(values).length && fields.every(field => field in values));
    };
    const movesFromOverlap = key => properties(key, ['left', 'width']) && allMatch(start, expectedStart, [key]) &&
      ['left', 'width'].every(field => near(expectedStart[key][field], final[key][field]) ||
        between(middle[key][field], expectedStart[key][field], final[key][field]));

    render({...b, read_at:b.read_at + 1});
    const sameCap = document.getAnimations().length;
    const restart = async (update, first = a, second = b) => {
      const {animations, middle} = await pauseMove(first, second);
      update();
      const resumed = document.getAnimations();
      const resumedStart = frame(resumed, 0);
      const clipped = clippedBoxes(middle);
      const resumedEnd = frame(resumed, 600);
      const samePlace = allMatch(resumedStart, clipped, fixed) && bars.every(key =>
        allMatch(resumedStart, clipped[key].width === 0 ? resumedEnd : clipped, [key]));
      const continued = resumed.length > 0 && animations.every(animation => animation.playState === 'idle');
      await finish();
      return continued && samePlace;
    };
    const capRestart = await restart(() => render(b), b, a);
    const sameCapRestart = await restart(() => render({...b, read_at:b.read_at + 1}));
    const queueRestart = await restart(() => showQueue(latest));
    const layoutRestart = await restart(() => fitLabels());

    const withNewRow = {...a, waiters:[...a.waiters.slice(1), {...a.waiters[0], key:'motion-new-row'}]};
    render(withNewRow);
    const newRow = row('wait:motion-new-row');
    const removedRow = row(waitTip);
    const newRowMoves = newRow.getAnimations({subtree:true});
    const changedRowsMove = document.getAnimations().length > 0;
    await finish();

    const heldRun = a.walk.find(run => run.reserved > 0 && run.queued);
    const local = {...heldRun, key:'motion-step', run_key:'motion-run'};
    const remote = {...heldRun, key:'motion-remote', kind:'mac-build', machine:'mac', name:'Mac',
      title:{unit:'',step:'Mac'}, reserved:0, used:a.total * 2};
    const railStart = {...a, walk:[local, remote]};
    const ended = {...local, key:'motion-between', started_at:0, between_steps:true,
      title:{...local.title, step:'Retains memory between steps'}};
    const railEnd = {...b, walk:[ended, {...remote, name:'Mac release validation across all packages', used:a.total / 2}]};
    render(railStart);
    await finish();
    const remoteBar = () => row('row:motion-remote').querySelector('.seg-remote');
    const from = remoteBar().getBoundingClientRect();
    const reserveFrom = box(row('row:motion-step').querySelector('.hatch'));
    const oldRow = row('row:motion-step');
    const oldTip = oldRow.dataset.tip;
    const oldLookup = document.querySelector('.wrow[data-run="motion-step"]') === oldRow;
    const oldTipText = JSON.stringify(tipText(oldTip, railStart));
    render(railEnd);
    const railMoves = document.getAnimations();
    frame(railMoves, 0);
    const bar = remoteBar(), track = bar.parentElement;
    const trackBounds = track.getBoundingClientRect();
    const now = bar.getBoundingClientRect();
    const held = row('row:motion-between'), reserve = held.querySelector('.hatch');
    const stableKey = held.dataset.tip !== oldTip &&
      JSON.stringify(tipText(held.dataset.tip, railEnd)) !== oldTipText &&
      railMoves.some(animation => animation.effect.target === reserve) &&
      allMatch({reserve:box(reserve)}, {reserve:clippedBar(reserveFrom, reserve)});
    const rowLookups = oldLookup && document.querySelector('.wrow[data-run="motion-between"]') === held;
    const samples = [0, 1, 150, 300, 450, 600].map(time => {
      frame(railMoves, time);
      return [...document.querySelectorAll('#walk .track .b')].map(part => {
        const box = part.getBoundingClientRect(), track = part.parentElement;
        const {left, right} = track.getBoundingClientRect();
        const y = (box.top + box.bottom) / 2;
        const outside = [left - 1, right + 1].some(x => document.elementsFromPoint(x, y).includes(part));
        return {left:box.left, right:box.right, contained:!outside && getComputedStyle(track).overflowX === 'hidden'};
      });
    });
    const firstStep = samples[0].every((part, index) =>
      Math.abs(part.left - samples[1][index].left) <= 1 && Math.abs(part.right - samples[1][index].right) <= 1);
    await finish(railMoves);
    const railFinal = remoteBar().getBoundingClientRect();

    render(a);
    await finish();
    const waitBar = () => row(waitTip).querySelector('.waitb');
    const oldWait = waitBar(), oldTrack = oldWait.parentElement;
    oldTrack.style.left = (oldTrack.getBoundingClientRect().left - oldWait.getBoundingClientRect().right - 4) + 'px';
    const waitFrom = oldWait.getBoundingClientRect();
    render(b);
    const newWait = waitBar();
    const waitMoves = document.getAnimations();
    frame(waitMoves, 0);
    const waitStart = box(newWait);
    const waitTrackLeft = newWait.parentElement.getBoundingClientRect().left;
    await finish(waitMoves);
    const waitFinal = box(newWait);

    // The Free amount follows its drawn bar: dark inside the bar, or normal beside it.
    const small = {...a, cap:a.cap - a.room + 1, room:1,
      ram:{...a.ram, cap_bytes:a.ram.cap_bytes - a.ram.room_bytes + gib, room_bytes:gib}};
    render(small);
    await finish();
    render(b);
    const freeMoves = document.getAnimations();
    const freeFrames = [];
    for (const time of [0, 100, 200, 300, 450, 599]) {
      frame(freeMoves, time);
      await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
      const label = document.querySelector('.free-amount'), text = label.getBoundingClientRect();
      const drawn = document.querySelector('.queue-head .roomb').getBoundingClientRect();
      const inside = label.classList.contains('in-bar');
      const normal = getComputedStyle(label).color === getComputedStyle(label.parentElement).color;
      freeFrames.push({inside, right:inside ? !normal && text.left >= drawn.left && text.right <= drawn.right
        : normal && (Math.abs(drawn.left - text.right - 6) <= 1 || Math.abs(text.left - drawn.right - 6) <= 1)});
    }
    await finish(freeMoves);

    // The bar and its amount do not cover the title: a second line stays until the motion ends.
    const bandReading = (cap, used) => ({...a, cap, room:cap - used, taken:used, ram:{...a.ram, cap_bytes:cap * gib,
      room_bytes:(cap - used) * gib, build_covered_bytes:used * gib, build_target_bytes:used * gib,
      queued_builds_bytes:0, build_tools_bytes:0, ci_bytes:0}});
    const bandState = () => {
      const band = document.querySelector('.walk-chart .queue-head');
      const title = band.querySelector('.queue-title').getBoundingClientRect();
      return {height:band.getBoundingClientRect().height, covered:['.roomb', '.free-amount'].some(part => {
        const box = band.querySelector(part).getBoundingClientRect();
        return box.left < title.right && title.left < box.right && box.top < title.bottom && title.top < box.bottom;
      })};
    };
    const nextFrames = () => new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
    const bandMotion = async (first, second, interrupt) => {
      render(first);
      await finish();
      await nextFrames();
      const states = [bandState()];
      render(second);
      for (const time of [0, 60, 180, 300, 599]) {
        frame(document.getAnimations(), time);
        await nextFrames();
        states.push(bandState());
        if (time === 180 && interrupt) render(interrupt);
      }
      await finish();
      await nextFrames();
      const last = bandState(), lines = lineParts();
      fitLabels();
      return {heights:states.map(state => state.height), covered:states.some(state => state.covered) || last.covered,
        last:last.height, settled:equalParts(lines, lineParts())};
    };
    const wideCap = bandReading(28, 16), idleCap = bandReading(24, 0);
    const bandMotions = {
      bar:await bandMotion(idleCap, wideCap), amount:await bandMotion(bandReading(6, 5), bandReading(17, 16)),
      open:await bandMotion(wideCap, idleCap),
      refreshed:await bandMotion(idleCap, wideCap, {...wideCap, read_at:wideCap.read_at + 1}),
      returned:await bandMotion(idleCap, wideCap, idleCap),
    };
    const bandLast = {bar:44, amount:44, open:60, refreshed:44, returned:60};

    const moving = moves.length > 0;
    const checks = {
      'free-amount-follows-bar': freeMoves.length > 0 && freeFrames.every(part => part.right) &&
        !freeFrames[0].inside && freeFrames.at(-1).inside,
      'second-line-until-motion-end': Object.entries(bandMotions).every(([name, {heights, covered, last, settled}]) =>
        !covered && settled && last === bandLast[name] && heights[0] === (name === 'open' ? 44 : 60) &&
        heights.slice(1).every(height => height === 60)),
      'cap-and-table-midpoint': fixed.every(key => properties(key, ['transform']) &&
        near(start[key].left, old[key].left) && between(middle[key].left, old[key].left, final[key].left)),
      'bars-midpoint': bars.some(key => expectedStart[key].width > 0) && bars.every(key =>
        expectedStart[key].width === 0 ? !targets.has(key) && allMatch(start, final, [key]) : movesFromOverlap(key)),
      'final-geometry': moving && allMatch(end, final),
      'text-gaps': moving && note.left < old['walk cap'].left && note.right > old['walk cap'].left &&
        coversNote(oldParts) && !coversNote(movingParts) && coversNote(finalParts) && !equalParts(movingParts, finalParts),
      'same-cap-still': moving && sameCap === 0,
      'restart-at-current-position': capRestart,
      'row-changes-immediate': changedRowsMove && !!newRow && !removedRow && newRowMoves.length === 0,
      'same-cap-refresh-restarts': sameCapRestart,
      'queue-redraw-restarts': queueRestart,
      'label-layout-restarts': layoutRestart,
      'run-key-survives-tip-change': stableKey,
      'run-keys-preserve-row-lookups': rowLookups,
      'track-narrowing-no-clip': railMoves.some(animation => animation.effect.target === bar) &&
        from.right - trackBounds.right > 3 && trackBounds.left - from.left > 3 &&
        near(now.left, trackBounds.left) && near(now.right, trackBounds.right) &&
        firstStep && samples.every(parts => parts.every(part => part.contained)) &&
        near(railFinal.width, trackBounds.width / 2),
      'disjoint-wait-bar-immediate': waitFrom.width > 2 && waitFrom.right < waitTrackLeft &&
        waitFinal.width > 2 && waitMoves.length > 0 && !waitMoves.some(animation => animation.effect.target === newWait) &&
        allMatch({wait:waitStart}, {wait:waitFinal}),
    };
    return {checks, freeFrames, bandMotions, gaps:{oldParts, movingParts, finalParts, noteY, noteLeft:note.left, noteRight:note.right,
      oldCap:old['walk cap'].left, finalCap:final['walk cap'].left},
      track:{from:[from.left, from.right], to:[trackBounds.left, trackBounds.right], start:[now.left, now.right],
        final:railFinal.width, firstStep, contained:samples.map(parts => parts.every(part => part.contained))},
      wait:{oldRight:waitFrom.right, trackLeft:waitTrackLeft, start:waitStart, final:waitFinal}};
  };
  return {measure, state, cancelState, pauseMove, prepareResize, refreshWhileReduced};
}

async function checkCapMotion(openReading, evaluate, call, desktopWidth) {
  const media = value => call('Emulation.setEmulatedMedia', {features:[
    {name:'prefers-color-scheme',value:'dark'}, {name:'prefers-reduced-motion',value},
  ]});
  const viewport = width => call('Emulation.setDeviceMetricsOverride', {width,height:1200,deviceScaleFactor:1,mobile:false});
  await media('no-preference');
  const {identifier} = await call('Page.addScriptToEvaluateOnNewDocument', {source:`(${observeFirstCapPaint})()`});
  let firstPaint, noCap, httpError, renderError;
  try {
    httpError = await openReading('http-error');
    renderError = await openReading('render-error');
    noCap = await openReading('no-cap');
    firstPaint = await openReading('good');
  } finally {
    await call('Page.removeScriptToEvaluateOnNewDocument', {identifier});
  }
  await evaluate(`(async () => {
    const style = document.createElement('style');
    style.id = 'cap-proof-transitions';
    style.textContent = '* { transition: none !important; }';
    document.head.append(style);
    await document.fonts.ready;
    window.capProof = (${capProofTools})();
  })()`);
  const {checks, ...measurements} = await evaluate('capProof.measure()');
  const still = paint => paint.reads === 1 && !paint.firstClass && paint.chartAnimations.length === 0 && paint.animations === 0;
  checks['first-paint-still'] = firstPaint.cap && still(firstPaint);
  checks['first-paint-no-cap'] = noCap.table && !noCap.cap && noCap.status !== 'Failed' && still(noCap);
  const recovery = httpError.recovery;
  checks['first-paint-http-error'] = httpError.reads === 1 && httpError.status === 'Failed' &&
    httpError.reason === 'HTTP 503' && !httpError.table && httpError.firstClass &&
    !recovery.before.hidden && recovery.before.opacity === '1' && recovery.painted?.hidden &&
    recovery.painted.opacity === '0' && recovery.painted.animations.length === 0 &&
    recovery.table && ['Live', 'Late'].includes(recovery.status) && !recovery.firstClass;
  checks['first-paint-render-error'] = renderError.reads === 1 && renderError.status === 'Failed' &&
    renderError.table && !renderError.firstClass;
  const begin = 'capProof.pauseMove().then(() => capProof.state())';
  await evaluate("document.querySelector('#cap-proof-transitions').remove()");
  const narrowWidth = desktopWidth - 160;
  const beforeResize = await evaluate(`capProof.prepareResize(${narrowWidth})`);
  let resize;
  try {
    await evaluate(`window.proofResize = new Promise(resolve => addEventListener('resize',
      () => resolve(capProof.cancelState()), {once:true})); void 0`);
    await viewport(narrowWidth);
    resize = await evaluate('window.proofResize');
    checks['resize-still'] = beforeResize.count > 0 && resize.width !== beforeResize.width &&
      beforeResize.label.transitions === 'opacity' && !beforeResize.label.hidden &&
      resize.label.transitions === 'opacity' && resize.label.hidden && resize.label.opacity === '0' &&
      resize.count === 0 && resize.final;
  } finally {
    await viewport(desktopWidth);
  }
  const beforeReduce = await evaluate(begin);
  let reduced;
  try {
    await evaluate(`window.proofMedia = new Promise(resolve => matchMedia('(prefers-reduced-motion: reduce)')
      .addEventListener('change', () => resolve(capProof.cancelState()), {once:true})); void 0`);
    await media('reduce');
    reduced = await evaluate('window.proofMedia');
    const refreshStill = await evaluate('capProof.refreshWhileReduced()');
    checks['reduced-motion-still'] = beforeReduce.count > 0 && !beforeReduce.reduced &&
      reduced.reduced && reduced.count === 0 && reduced.final && refreshStill;
  } finally {
    await media('no-preference');
  }
  const outcomes = {resize:[beforeResize.label, resize.label, resize.transitions, resize.final],
    reduced:[beforeReduce.count, reduced.count, reduced.final]};
  assert.ok(Object.values(checks).every(Boolean),
    'Cap motion: ' + JSON.stringify({checks, firstPaint, noCap, httpError, renderError, outcomes, ...measurements}));
  return checks;
}

// CHROME_DEBUGGER names a Chrome that the caller shares across proofs; this proof then uses only its own tab.
// Otherwise one process holds the run folder and Chrome. It ends both when this proof ends, also after a SIGKILL.
const sharedDebugger = process.env.CHROME_DEBUGGER;
const browser = sharedDebugger ? undefined : spawn(process.env.PYTHON || 'python3', ['-c',
  'from scripts.build_queue.test_memory_feed_render import hold_proof_chrome; hold_proof_chrome()'],
  {cwd:repo, detached:true, stdio:['pipe','pipe','inherit']});
const browserEnded = browser && new Promise(resolve => {
  browser.once('exit', resolve);
  browser.once('error', resolve);
});
const [temporaryFolder, endpoint] = sharedDebugger ? [tmpdir(), sharedDebugger]
  : JSON.parse(await Promise.race([
    new Promise(resolve => browser.stdout.once('data', resolve)),
    browserEnded.then(() => { throw new Error('The browser of the proof did not start.'); }),
  ]));
const folder = callerFolder && !runningCardShots && !runningHeaderShot ? resolve(callerFolder)
  : await mkdtemp(join(temporaryFolder, 'memory-page-proof-'));
try {
  await mkdir(folder, {recursive:true});
  // PAGE_PROOF_FIXTURE names a folder with the fixture files built before; the proof copies them.
  const sharedFixture = liveAwsCostSource || runningCardShots ? undefined : process.env.PAGE_PROOF_FIXTURE;
  if (sharedFixture) {
    for (const name of ['memory_live.html', 'fixtures.json', 'legend_ram.json', 'aws_cost_fixture.json'])
      await copyFile(join(sharedFixture, name), join(folder, name));
    await cp(join(sharedFixture, 'program_memory'), join(folder, 'program_memory'), {recursive:true});
  }
  const fixtureBuild = sharedFixture ? '' : 'from scripts.build_queue.test_memory_hover import write_page_proof_fixture; write_page_proof_fixture(Path(sys.argv[1])); ';
  const runningFixtures = runningCardShots
    ? 'from scripts.build_queue.test_memory_hover import write_running_card_fixture; write_running_card_fixture(Path(sys.argv[1])); ' : '';
  if (!liveAwsCostSource && (fixtureBuild || runningFixtures)) execFileSync(process.env.PYTHON || 'python3', ['-c',
    'from pathlib import Path; import sys; ' + fixtureBuild + runningFixtures, folder],
    {cwd:repo, env:{...process.env, HERDR_BIN:'/nonexistent/herdr'}, stdio:['ignore','ignore','inherit']});
  const page = await readFile(join(liveAwsCostSource ?? folder, 'memory_live.html'));
  const beforePath = queueDragProof || queueRowsProof || standingProof || outsideQueueProof ? comparison : focusedProof ? null : previousPage;
  const beforePage = beforePath ? (await readFile(beforePath, 'utf8'))
    .replace('__MEMORY_FEED_INTERVAL_SECONDS__', '0.125') : null;
  const swapBeforePage = !gateMode && process.env.SWAP_BEFORE_PAGE
    ? (await readFile(process.env.SWAP_BEFORE_PAGE, 'utf8')).replace('__MEMORY_FEED_INTERVAL_SECONDS__','0.125') : null;
  const queuedComparison = comparison === '--queued';
  const consoleComparison = comparison === '--console';
  const stepNamesComparison = comparison === '--step-names';
  const ownersComparison = comparison === '--owners';
  const cloudOwnerComparison = comparison === '--cloud-owner';
  const blocksComparison = comparison === '--blocks';
  const identityComparison = comparison === '--identity';
  const waitTipComparison = comparison === '--wait-tip';
  const macrouteComparison = comparison === '--macroute';
  const headcountComparison = comparison === '--headcount';
  const rowAskComparison = comparison === '--rowask';
  const awsCostsComparison = comparison === '--awscosts';
  const comparisonImages = Boolean(comparison || beforePage || swapBeforePage || requestedShot);
  const readings = liveAwsCostSource
    ? {good: JSON.parse(await readFile(join(liveAwsCostSource, 'memory.json'), 'utf8'))}
    : JSON.parse(await readFile(join(folder, 'fixtures.json'), 'utf8'));
  const base = readings.good;
  const queueShot = queueRowsProof && !beforePage;
  const liveFixtureTime = queueShot || guestTipProof;
  const fixtureTime = approvedAwsCostShot ? Date.parse('2026-11-23T20:00:00Z') / 1000
    : liveFixtureTime ? Math.floor(Date.now() / 1000) : base.read_at;
  const clockTime = liveAwsCostSource ? Date.now() : fixtureTime * 1000;
  if (liveAwsCostSource) {
    base.report = JSON.parse(await readFile(join(liveAwsCostSource, 'report.json'), 'utf8'));
  } else {
    await prepareFixtures();
  }

  async function prepareFixtures() {
    const costs = JSON.parse(await readFile(join(folder, 'aws_cost_fixture.json'), 'utf8'));
    if (approvedAwsCostShot) prepareApprovedAwsCosts(costs);
    readings.aws_costs = {...structuredClone(readings.good), report_version:'aws-cost-proof',
      report:{...readings.good.report, aws_costs:costs}};
    for (const reading of Object.values(readings)) {
      const shift = fixtureTime - reading.read_at;
      for (const row of reading.walk) {
        if (row.started_at) row.started_at += shift;
        if (row.read_at) row.read_at += shift;
        for(const part of row.parts || []) if(part.started_at) part.started_at += shift;
      }
      for (const waiter of reading.waiters) waiter.since += shift;
      if (liveFixtureTime) reading.fresh_until += shift;
      reading.read_at = fixtureTime;
    }
    base.waiters = structuredClone(readings.spacing.waiters);
    base.walk.find(row => row.queued).progress = {kind:'RowProgress', phase:'testing', done:8, total:10, percent:80, unit:'modules'};
    base.walk.find(row => row.queued).unit = 'handler';
    base.walk.find(row => row.queued).showrunner = 'sdlc';
    const swapRow = (name, kind, bytes, pool='outside', extra={}) => ({name, detail:'fixture owner', kind, pool,
      category:'', members:[], owner_count:0, bytes, swap:bytes/1024**3, ...extra});
    const swapOwners = Array.from({length:31}, (_, index) => swapRow('group '+index, 'owner', (31-index)*1024**3/64,
      'outside', {owner_count:1}));
    const smaller = swapOwners.slice(base.swap_rows);
    const groupedBytes = smaller.reduce((sum,row)=>sum+row.bytes,0);
    const swapUsed = swapOwners.reduce((sum,row)=>sum+row.bytes,0)+1031;
    base.swap = {used_bytes:swapUsed, capacity_bytes:8*1024**3, builds_ci_bytes:0, outside_bytes:swapUsed,
      reserve_share_percent:50};
    base.swap_by = [...swapOwners.slice(0,base.swap_rows),
      swapRow(smaller.length+' smaller groups', 'smaller', groupedBytes, 'outside',
        {members:smaller.map(row=>({name:row.name, bytes:row.bytes})), owner_count:smaller.length}),
      swapRow('Unclassified groups', 'ungrouped', 1024),
      swapRow('Not attributed', 'unattributed', 7),
      swapRow('All swap used', 'total', swapUsed, 'all')];
    readings.shrink = structuredClone(base);
    const extra = structuredClone(base.walk.find(row => row.queued));
    extra.name = 'second nextest'; extra.pid = 222; extra.key += '-second';
    readings.shrink.walk.unshift(extra);
    readings.shrink.waiters = [];
  }
  function prepareApprovedAwsCosts(costs) {
    Object.assign(costs, {zone:'America/Los_Angeles', today:'2026-11-23', price_day:'2026-11-18',
      read_at:Date.parse('2026-11-19T18:43:00Z') / 1000,
      next_read_at:Date.parse('2026-11-20T18:43:00Z') / 1000, read_error:'AWS refuses the key'});
    const daysWithoutRuns = [23,22,21,20].map(day => {
      const amount = day === 20 ? '2.00' : '0.94';
      return {day:'2026-11-' + day, state:'estimate', amount_usd:amount, runs:0, jobs:[], hana:null,
        units:[], unrecorded_compute_usd:'0.00', no_run_usd:amount, runs_list:[]};
    });
    const [nov19, nov18] = costs.days;
    Object.assign(nov18, {state:'billed', amount_usd:'7.73'});
    Object.assign(nov19, {amount_usd:'5.53', runs:194, no_run_usd:'1.71'});
    Object.assign(nov19.hana, {cost_usd:'0.70', idle_usd:'0.69', idle_seconds:8572});
    const attempts = nov19.runs_list.filter(run => run.kind === 'hana');
    const gates = nov19.runs_list.filter(run => run.kind === 'gate');
    gates.push({...gates.at(-1), id:'fixture-extra'});
    function setGroup(runs, job, cents) {
      const share = Math.floor(cents / runs.length), extra = cents % runs.length;
      runs.forEach((run, index) => {
        run.job = job;
        run.cost_usd = ((share + Number(index < extra)) / 100).toFixed(2);
      });
    }
    setGroup(gates.slice(0,66), 'test affected', 107);
    setGroup(gates.slice(66), 'test all', 205);
    setGroup(attempts, null, 1);
    attempts.forEach((run, index) => Object.assign(run, {
      seconds:[0,0,0,44,47,41,50][index], region:'us-east-2', machine:'m7a.4xlarge',
    }));
    nov19.runs_list = [...gates, ...attempts];
    for (const day of costs.days) {
      for (const run of day.runs_list) run.unit = null;
    }
    costs.days.unshift(...daysWithoutRuns);
  }
  function pngPixels(buffer) {
    let width, height, channels;
    const chunks = [];
    for (let offset = 8; offset < buffer.length;) {
      const size = buffer.readUInt32BE(offset);
      const kind = buffer.toString('ascii', offset + 4, offset + 8);
      const data = buffer.subarray(offset + 8, offset + 8 + size);
      if (kind === 'IHDR') {
        width = data.readUInt32BE(0); height = data.readUInt32BE(4);
        channels = data[9] === 2 ? 3 : data[9] === 6 ? 4 : 0;
        if (data[8] !== 8 || !channels) throw new Error('Unsupported screenshot format');
      }
      if (kind === 'IDAT') chunks.push(data);
      offset += size + 12;
    }
    const raw = inflateSync(Buffer.concat(chunks));
    const stride = width * channels;
    const pixels = Buffer.alloc(height * stride);
    let offset = 0;
    const paeth = (a,b,c) => {
      const p=a+b-c, da=Math.abs(p-a), db=Math.abs(p-b), dc=Math.abs(p-c);
      return da<=db&&da<=dc?a:db<=dc?b:c;
    };
    for (let y=0;y<height;y++) {
      const filter=raw[offset++];
      for (let x=0;x<stride;x++) {
        const at=y*stride+x, left=x>=channels?pixels[at-channels]:0;
        const above=y?pixels[at-stride]:0, corner=y&&x>=channels?pixels[at-stride-channels]:0;
        const correction=[0,left,above,Math.floor((left+above)/2),paeth(left,above,corner)][filter];
        pixels[at]=(raw[offset++]+correction)&255;
      }
    }
    return (x,y)=>[...pixels.subarray(y*stride+x*channels,y*stride+x*channels+3)];
  }

  let servedReading = base;
  let memoryReadStatus = 200;
  let currentFixture = base;
  const killTime = killProof ? execFileSync(process.env.PYTHON || 'python3', ['-c', [
    'from datetime import datetime',
    'from scripts.lib.user_zone import user_zone',
    'print(datetime.fromisoformat("2026-11-19T00:41:00+00:00").astimezone(user_zone()).strftime("%H:%M %Z"))',
  ].join('\n')], {cwd:repo, encoding:'utf8'}).trim() : '';
  const outageView = killCellProof?.includes('S3') ? execFileSync(process.env.PYTHON || 'python3', ['-c',
    'from scripts.review_links.browser_test_support import outage_view_script; print(outage_view_script())'],
    {cwd:repo, encoding:'utf8'}) : '';
  // The contrast ratio of a text or an outline on its background, as a page function.
  const contrastRatio = `(foreground, background, opacity = 1) => {
    const canvas = document.createElement('canvas');
    canvas.width = canvas.height = 1;
    const pixel = canvas.getContext('2d', {willReadFrequently:true});
    const luminance = () => {
      const channels = Array.from(pixel.getImageData(0, 0, 1, 1).data.slice(0, 3));
      const linear = channels.map(value => {
        const s = value / 255;
        return s <= 0.04045 ? s / 12.92 : ((s + 0.055) / 1.055) ** 2.4;
      });
      return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2];
    };
    pixel.fillStyle = background;
    pixel.fillRect(0, 0, 1, 1);
    const second = luminance();
    pixel.fillStyle = foreground;
    pixel.globalAlpha = opacity;
    pixel.fillRect(0, 0, 1, 1);
    const first = luminance();
    return (Math.max(first, second) + 0.05) / (Math.min(first, second) + 0.05);
  }`;
  const killMessage = (step, pid) => `nate killed your run "${step}" (pid ${pid}) from the Builds page at ${killTime}.`;
  const killWarning = name => `The run stops at once and its work is lost. This message goes to ${name}:`;
  const killWordsLabel = 'Your own words, added to the message (optional)';
  const killPath = '/console/build-kill';
  const killRef = 'a'.repeat(64);
  const killStep = killVerifyShot ? 'nextest' : 'check';
  const killOffer = {handle:'b'.repeat(64),pid:2712994,started_by:'impl3, a worker of unit-board',
    recipient_name:'impl3',step:killStep,
    message:killMessage(killStep, 2712994)};
  const researchRef = 'c'.repeat(64);
  // A test run row on AWS and on the mac-linux guest: Kill stops its copies.py run (List 1010).
  const everyRowOffers = {};
  const researchOffer = {handle:'e'.repeat(64),pid:2637799,started_by:'test, a worker of research',
    recipient_name:'test',step:'nextest',
    message:killMessage('nextest', 2637799)};
  const killedResult = {reference:killRef,step:'check',pid:killOffer.pid,stop:'Stopped',delivery:'Message sent',
    time:killTime,recipient_role:'worker',recipient_name:'impl3',kill_number:1};
  const killToken = 'fixture-token';
  const killRefreshSeconds = 17;
  const stoppingResult = {...killedResult,stop:'Stopping',delivery:''};
  const outsideRows = readings.outside_queue?.outside_queue ?? [];
  const outsideRow = outsideRows.find(row => row.pid === 8102);
  const outsideRef = outsideRow?.kill_ref;
  const outsideOffers = Object.fromEntries(outsideRows.map(row => [row.kill_ref, {
    handle:'d'.repeat(64), pid:row.pid, started_by:row.pid === 8102 ? 'test, a worker of queue' : 'builds, a showrunner',
    recipient_name:row.owner, step:row.command,
    message:killMessage(row.command, row.pid),
  }]));
  const outsideStopped = {reference:outsideRef,step:outsideRow?.command,pid:outsideRow?.pid,
    stop:'Stopped',delivery:'Message sent',time:killTime,recipient_role:'worker',recipient_name:outsideRow?.owner,
    kill_number:2};
  // The offers of the rows that share one Kill (List 1010).
  let sharedOffers = {};
  let killPost;
  let killPostReply;
  let killRequest;
  let killAttempt;
  const incompleteReply = Symbol('incomplete reply');
  let killResults = [];
  let retainedKillResults = [];
  let killReadReferences = new Set();
  let killReadFailed = false;
  let killReadCount = 0;
  let killRowListed = true;
  let killOfferAvailable = true;
  // List 281: with a hold time, the fixture holds the Kill as the console server does.
  let killHoldSeconds = 0;
  let killUndone = false;
  let submittedItem;
  const rowRecipientReason = '(why avery? because avery is the producer of builds, and builds owns the Builds page)';
  let queueFixture = null;
  let queuePost;
  let queuePostCount = 0;
  let queueUndoSeconds = 5;
  let queueRefusal = null;
  const accessDelays = [];
  let lostMoveId = null;
  let loseMoveReply = false;
  let moveHold = null;
  const moveReplies = new Map();
  let unnamedPlace = -1;
  let confirmedQueueLine = null;
  const undoAnchors = new Map();
  function setQueueWaiters(rows) {
    let place = 0;
    queueFixture.waiters = rows.map(row => row.kind === 'cloud' ? row : {...row, place:++place});
  }
  const unnamed = {row_id:'unnamed-wait'};
  const fixtureMoveLine = reading => {
    const members = reading.waiters.filter(row => row.move).map(row => row.move);
    if (unnamedPlace >= 0) members.splice(unnamedPlace, 0, unnamed);
    return {revision:reading.move_revision, members, kept_runs:(reading.held_places ?? []).map(row => row.key)};
  };
  // The chart file of a run: from the fixture folder, or from chartFiles when a check gives its own. chartHold delays the reply.
  let chartReads = 0, chartHold;
  const chartFiles = new Map();
  const server = createServer(async (req, res) => {
    if (req.url.startsWith('/program_memory/')) {
      chartReads++;
      await chartHold;
      const chart = chartFiles.get(req.url) ?? await readFile(join(folder, req.url), 'utf8').catch(() => null);
      res.writeHead(chart === null ? 404 : 200, {'Content-Type':'application/json'}).end(chart ?? '{}');
      return;
    }
    if (req.method === 'POST' && req.url.startsWith('/send-hold/') && req.url.endsWith('/confirm')) {
      // The page confirms each final reply. This request is not a Kill result.
      res.writeHead(200, {'Content-Type':'application/json'}).end('{}');
      return;
    }
    if (req.url.split('?', 1)[0] === '/console/review/new-item') {
      res.writeHead(200, {'Content-Type':'application/json'});
      if (req.method === 'POST') {
        const chunks = [];
        for await (const chunk of req) chunks.push(chunk);
        const payload = JSON.parse(Buffer.concat(chunks));
        if (payload.page_capture) {
          server.emit('page-capture', payload.page_capture);
          res.end('{}');
        } else {
          submittedItem = payload;
          res.end(JSON.stringify({id:'Q1'}));
        }
      } else {
        const page = new URL(req.url, 'http://localhost').searchParams.get('page');
        res.end(JSON.stringify({token:'proof-token',recipients:[
          {id:'fixture-hana',name:'hana',proposal:true}, {id:'fixture-avery',name:'avery',proposal:true}
        ], ...(page === 'builds' ? {page_owner:'fixture-avery', row_recipient_reason:rowRecipientReason} : {})}));
      }
      return;
    }
    if (req.url === '/console/builds/queue-move') {
      const json = (status, result) => {
        res.writeHead(status, {'Content-Type':'application/json'});
        res.end(JSON.stringify(result));
      };
      if (!queueFixture) return json(403, {});
      if (req.method === 'GET') {
        const access = {token:'fixture-token', highlight_seconds:20, undo_seconds:queueUndoSeconds,
          reply_seconds:15, repeat_seconds:2};
        await accessDelays.shift();
        return json(200, access);
      }
      req.setEncoding('utf8');
      let body = '';
      for await (const part of req) body += part;
      const request = JSON.parse(body);
      queuePost = request;
      queuePostCount++;
      await moveHold;
      const {revision, row_id, destination} = request;
      const rows = queueFixture.waiters;
      const ordered = rows.filter(row => row.move);
      const {members} = fixtureMoveLine(queueFixture);
      const line = () => ({...fixtureMoveLine(queueFixture), members});
      assert.ok(revision);
      if (!members.some(item => item.row_id === row_id)) return json(409, {reason:'That step left the queue.', line:line()});
      const undo = request.kind === 'QueueUndoRequest';
      if (!undo) assert.equal(request.kind, 'QueueMoveRequest');
      assert.deepEqual(Object.keys(request).sort(), undo
        ? ['kind', 'move_request_id', 'request_id', 'revision', 'row_id', 'token']
        : ['destination', 'kind', 'request_id', 'revision', 'row_id', 'token']);
      if (queueRefusal && (!queueRefusal.row || queueRefusal.row === row_id)) {
        const refusal = queueRefusal;
        if (refusal.once) [queueRefusal, moveHold] = [null, refusal.hold];
        refusal.requestId = request.request_id;
        return json(refusal.status, {reason:refusal.reason, line:line()});
      }
      if (moveReplies.has(request.request_id)) return json(200, moveReplies.get(request.request_id));
      const previous = undoAnchors.get(request.move_request_id);
      const drop = undo
        ? previous === null ? {kind:'QueueHeadDrop'} : {kind:'QueueDrop', neighbor:previous, side:'after'}
        : destination;
      if (drop.kind !== 'QueueHeadDrop' && !members.some(item => item.row_id === drop.neighbor)) {
        return json(409, {reason:'The old neighbor left the queue.', line:line()});
      }
      const index = members.findIndex(item => item.row_id === row_id);
      undoAnchors.set(request.request_id, members[index - 1]?.row_id ?? null);
      const [member] = members.splice(index, 1);
      const next = drop.kind === 'QueueHeadDrop' ? 0
        : members.findIndex(item => item.row_id === drop.neighbor) + (drop.side === 'after' ? 1 : 0);
      members.splice(next, 0, member);
      unnamedPlace = members.indexOf(unnamed);
      const byId = new Map(ordered.map(row => [row.move.row_id, row]));
      const shown = members.filter(item => byId.has(item.row_id)).map(item => byId.get(item.row_id));
      let indexShown = 0;
      setQueueWaiters(rows.map(item => item.move ? shown[indexShown++] : item));
      queueFixture.move_revision += '1';
      // Readings of this fixture written after the answer hold the move.
      queueFixture.read_at += 1;
      confirmedQueueLine = line();
      const reply = {line:confirmedQueueLine, answered_at:queueFixture.read_at - 0.5};
      moveReplies.set(request.request_id, reply);
      if (loseMoveReply) {
        [loseMoveReply, lostMoveId] = [false, request.request_id];
        return res.end();
      }
      return json(200, reply);
    }
    if (killHoldSeconds && req.url.startsWith('/send-hold/')) {
      res.setHeader('Content-Type','application/json');
      if (req.method === 'POST' && req.url.endsWith('/undo')) {
        killUndone = true;
        res.end(JSON.stringify({outcome:'undone'}));
        return;
      }
      // The held Kill leaves after the Undo time; the page reads its answer here.
      res.setHeader('X-Send-Hold-Outcome','result');
      killPostReply = outcome => res.end(outcome === incompleteReply ? '{'
        : JSON.stringify(typeof outcome === 'string' ? {reason:outcome} : {result:outcome}));
      server.emit('kill-post');
      return;
    }
    if (req.url === killPath || req.url.startsWith(killPath + '?')) {
      res.setHeader('Content-Type','application/json');
      if (!killProof) {
        res.writeHead(403).end('{}');
      } else if (req.method === 'POST') {
        if (killShot || killVerifyShot || killBothShot || killEveryRow || killSharedShot) {
          res.writeHead(405).end('{}');
          return;
        }
        const fields = [];
        req.setEncoding('utf8');
        req.on('data', part => fields.push(part));
        req.on('end', () => {
          killPost = Object.fromEntries(new URLSearchParams(fields.join('')));
          killRequest = req.headers['x-undo-request'];
          killAttempt = req.headers['x-attempt'];
          if (killHoldSeconds && req.headers['x-undo-hold'] === '1') {
            res.writeHead(202, {'X-Send-Hold':'held'})
              .end(JSON.stringify({hold:req.headers['x-undo-request'], seconds:killHoldSeconds}));
            return;
          }
          killPostReply = outcome => {
            if (outcome === incompleteReply) {
              res.end('{');
              return;
            }
            if (outcome instanceof Error) {
              res.writeHead(409).end('{}');
              return;
            }
            if (typeof outcome === 'string') {
              res.writeHead(409).end(JSON.stringify({reason:outcome}));
              return;
            }
            res.end(JSON.stringify({result:outcome}));
          };
          server.emit('kill-post');
        });
      } else {
        killReadCount++;
        if (killReadFailed) {
          res.writeHead(503).end('{}');
          return;
        }
        const offers = {[killRef]:killOffer, ...(killShot || killVerifyShot ? {} : outsideOffers)};
        if (killBothShot) offers[researchRef] = researchOffer;
        if (killEveryRow) Object.assign(offers, everyRowOffers);
        Object.assign(offers, sharedOffers);
        const query = new URL(req.url, 'http://localhost').searchParams;
        killReadReferences = new Set(query.getAll('reference'));
        const listed = [
          ...servedReading.walk,
          ...servedReading.outside_queue,
        ].flatMap(row => row.kill_ref ? [row.kill_ref] : []);
        const localIndex = listed.indexOf(killRef);
        if (!killRowListed && localIndex >= 0) listed.splice(localIndex, 1);
        const results = [...killResults,
          ...retainedKillResults.filter(result => listed.includes(result.reference)
            && !killResults.some(current => current.reference === result.reference))];
        for (const result of results) if (result.stop !== 'Stop unconfirmed') delete offers[result.reference];
        if (!killRowListed || !killOfferAvailable) delete offers[killRef];
        for (const [reference, offer] of Object.entries(offers)) {
          offers[reference] = {...offer, kill_number:results.find(result => result.reference === reference)?.kill_number ?? 0};
        }
        const outside = servedReading.outside_queue.flatMap(row => row.kill_ref ? [row.kill_ref] : []);
        res.end(JSON.stringify({token:killToken,listed,outside,offers,results,refresh_seconds:killRefreshSeconds}));
      }
      return;
    }
    const isData = req.url.startsWith('/memory.json'), isReport = req.url.startsWith('/report.json');
    res.writeHead(isData ? memoryReadStatus : 200,
      {'Content-Type':isData || isReport ? 'application/json' : 'text/html; charset=utf-8'});
    let reading = servedReading;
    if (isData && reading.move_revision?.startsWith('fixture')) {
      const move_line = fixtureMoveLine(reading);
      let keptBefore = 0;
      const places = new Map(move_line.members.map((member, index) => {
        keptBefore = Math.max(keptBefore, member.kept_before ?? 0);
        return [member.row_id, index + 1 + keptBefore];
      }));
      const held_places = (reading.held_places ?? []).map((row, index) => {
        const after = move_line.members.findIndex(member => member.kept_before > index);
        return {...row, position:(after < 0 ? move_line.members.length : after) + index + 1};
      });
      reading = {...reading, move_line, waiters:reading.waiters.map(row =>
        row.move ? {...row, place:places.get(row.move.row_id)} : row), held_places};
    }
    const report = awsCostShots || reading.report_version === 'running-header-proof' ? reading.report : base.report;
    res.end(isData ? JSON.stringify(reading) : isReport ? JSON.stringify(report)
      : req.url === '/before.html' ? beforePage : req.url === '/swap-before.html' ? swapBeforePage : page);
  });
  try {
    server.listen(0, '127.0.0.1');
    await once(server, 'listening');
    let debuggerError;
    try {
      let targetId;
      let ws;
      // Set when the proof tab is attached; the stop reads the page state through it.
      let readPageState;
      const pending = new Map();
      const events = new Map();
      const rejectPending = error => {
        debuggerError ||= error;
        for (const request of pending.values()) request.reject(debuggerError);
        for (const event of events.values()) event.reject(debuggerError);
        pending.clear();
        events.clear();
      };
      // The test's hang guard stops the proof with SIGTERM. The proof then names what it still waits for.
      process.once('SIGTERM', () => {
        const opened = Date.now();
        const requests = [...pending.values()].map(request =>
          `${[request.method, request.detail].filter(Boolean).join(' ')} (${Math.round((opened - request.sent) / 1000)} s)`);
        const lines = [`page proof stopped: debugger ${ws ? ['connecting', 'open', 'closing', 'closed'][ws.readyState] : 'not started'}`,
          `open DevTools requests: ${requests.length ? requests.join('; ') : 'none'}`,
          `open DevTools events: ${events.size ? [...events.keys()].join('; ') : 'none'}`];
        lines.push(`queue move posts to the stub: ${queuePostCount}, last ${queuePost?.kind ?? 'none'}`);
        writeSync(2, lines.join('\n') + '\n');
        // The open requests fail, so the proof ends through its own cleanup.
        const stop = () => rejectPending(new Error('The page proof was stopped.'));
        if (!readPageState || ws?.readyState !== 1) return stop();
        // Chrome still answers a new request beside one that waits; the guard's SIGKILL ends a page that does not.
        readPageState().then(state => writeSync(2, `page state: ${JSON.stringify(state)}\n`),
          error => writeSync(2, `page state unread: ${error.message}\n`)).finally(stop);
      });
      browserProof: try {
        ws = new WebSocket(endpoint);
        ws.addEventListener('close', ({code, reason}) => rejectPending(
          new Error(`Chrome debugger connection closed. Code ${code}.${reason && ` ${reason}`}`)));
        await new Promise((resolve, reject) => {
          ws.addEventListener('open', resolve);
          ws.addEventListener('close', () => reject(debuggerError));
        });
        let id = 0;
        ws.addEventListener('message', event => {
          const message = JSON.parse(event.data);
          if (message.id) {
            const request = pending.get(message.id);
            pending.delete(message.id);
            if (!request) return;
            if (message.error) request.reject(new Error(JSON.stringify(message.error)));
            else request.resolve(message.result);
          } else {
            const key = `${message.sessionId || ''}:${message.method}`;
            if (events.has(key)) { events.get(key).resolve(message.params); events.delete(key); }
          }
        });
        const send = (method, params = {}, sessionId) => new Promise((resolve, reject) => {
          if (debuggerError) { reject(debuggerError); return; }
          const next = ++id;
          const detail = method === 'Runtime.evaluate' ? JSON.stringify(params.expression.trim().slice(0, 240)) : '';
          pending.set(next, {resolve,reject,method,detail,sent:Date.now()});
          ws.send(JSON.stringify({id:next,method,params,...(sessionId ? {sessionId} : {})}));
        });
        // A tab behind another tab in its window is hidden, and its animation frames never run.
        // Its own window keeps the proof tab in front of the startup tab and of any other proof's tab.
        ({targetId} = await send('Target.createTarget', {url:'about:blank',newWindow:true}));
        const {sessionId} = await send('Target.attachToTarget', {targetId,flatten:true});
        const call = (method,params) => send(method,params,sessionId);
        // The page's own queue state, for the stop report: the status line, the move controls and the pending moves.
        readPageState = async () => (await call('Runtime.evaluate', {returnByValue:true, expression:`({
          path:location.pathname,
          status:document.querySelector('#queue-status')?.textContent ?? null,
          handles:[...document.querySelectorAll('.queue-grip')].map(button => button.dataset.moveId),
          drag:typeof queueDrag === 'undefined' ? null : Boolean(queueDrag),
          moves:typeof queueMoves === 'undefined' ? null : queueMoves.map(move => ({row:move.rowId, answered:move.answeredAt})),
          ready:typeof displayedQueue === 'undefined' || !displayedQueue ? null : displayedQueue.queueReady !== false
        })`})).result.value;
        // Only one window has the input focus; the focus checks need it in this window.
        await call('Emulation.setFocusEmulationEnabled', {enabled:true});
        const evaluate = async expression => {
          const result = await call('Runtime.evaluate', {expression,returnByValue:true,awaitPromise:true});
          if (result.exceptionDetails) throw new Error(JSON.stringify(result.exceptionDetails));
          return result.result.value;
        };
        await call('Page.enable');
        // The checks see no scrollbars; only the scrollbar check shows them.
        await call('Emulation.setScrollbarsHidden', {hidden:true});
        await call('Page.addScriptToEvaluateOnNewDocument', {
          source:'window.proofSetInterval = window.setInterval; window.setInterval = () => 0;'
            + 'Date.now = () => ' + clockTime + ';'});
        await call('Emulation.setEmulatedMedia', {features:[{name:'prefers-color-scheme',value:'dark'}]});
        const desktopWidth = gateMode ? 1400 : 1600;
        await call('Emulation.setDeviceMetricsOverride', {width:desktopWidth,height:1200,deviceScaleFactor:1,mobile:false});
        const openPage = async path => {
          currentFixture = servedReading;
          const loaded = new Promise((resolve, reject) => events.set(`${sessionId}:Page.loadEventFired`, {resolve,reject}));
          await Promise.all([loaded, call('Page.navigate', {url:`http://127.0.0.1:${server.address().port}/${path}`})]);
        };
        const navigate = async (path, freezeRender = true) => {
          await openPage(path);
          await evaluate(`(async () => {
          const style = document.createElement('style');
          style.textContent = '* { transition: none !important; }';
          document.head.append(style);
          await ${path === 'memory_live.html' || queueDragProof ? 'pageRefresh.refresh(true)' : 'tick()'};
          if (typeof reportRequest !== 'undefined') await reportRequest;
          window.proofTip = (kind, index) => kind + ':' + (kind === 'row' ? latest.walk : latest.waiters)[index].key;
          window.proofRun = index => latest.walk[index].key;
          window.renderReading = render;
          window.proofData = structuredClone(latest);
          if (${freezeRender}) window.render = () => {};
          await document.fonts.ready;
          const legend = document.querySelector('.legend-box');
          if (${JSON.stringify(path)} === 'memory_live.html' && legend.open) throw new Error('The legend starts open.');
          // The proof measures the legend, so it opens it as a click does.
          if (legend) legend.open = true;
          fitLabels();
          })()`);
        };
        if (!focusedProof) {
          await checkWaitingMachineTip(navigate, evaluate, call);
          await call('Emulation.setDeviceMetricsOverride', {width:desktopWidth,height:1200,deviceScaleFactor:1,mobile:false});
        }
        if (runningHeaderShot || !focusedProof) {
          servedReading = tallRunningReading(readings, runningHeaderShot ? [] : readings.spacing.waiters);
          const shotPath = runningHeaderShot ? join(resolve(callerFolder), 'header-held.png') : null;
          if (shotPath) await mkdir(dirname(shotPath), {recursive:true});
          await checkRunningHeader(navigate, evaluate, call, shotPath);
          if (shotPath) {
            console.log(JSON.stringify({pass:true,proof:'Running header',path:shotPath}));
            break browserProof;
          }
          servedReading = base;
          await call('Emulation.setDeviceMetricsOverride', {width:desktopWidth,height:1200,deviceScaleFactor:1,mobile:false});
        }
        if (capMotionProof || gateMode && !focusedProof) {
          const openReading = async mode => {
            servedReading = mode === 'no-cap' ? readings.old_cap : mode === 'render-error' ? {...base, outside_queue:[{}]} : base;
            memoryReadStatus = mode === 'http-error' ? 503 : 200;
            try {
              await openPage('memory_live.html');
              const paint = await evaluate('window.firstCapPaint');
              if (mode !== 'http-error') return paint;
              memoryReadStatus = 200;
              return {...paint, recovery:await evaluate(`(${recoverFirstCapPaint})()`)};
            } finally {
              servedReading = base;
              memoryReadStatus = 200;
            }
          };
          const checks = await checkCapMotion(openReading, evaluate, call, desktopWidth);
          if (capMotionProof) {
            console.log(JSON.stringify({pass:true,proof:'Cap motion',checks}));
            break browserProof;
          }
        }
        if (freeBandProof) {
          // List 1165: the Running title and the Waiting row have one band look. Free is in its bar, or left of a narrow bar.
          // Near the title, the bar and its amount are on a second line.
          const gib = 1024 ** 3, wideFree = Math.round(19.2 * gib);
          const {queued_builds_bytes, build_covered_bytes, build_tools_bytes, ci_bytes = 0} = base.ram;
          const cap_bytes = queued_builds_bytes + build_covered_bytes + build_tools_bytes + ci_bytes + wideFree;
          const shots = [], trackLeft = {};
          for (const [name, width, room_bytes, lines] of [['wide', 1440, wideFree, 1], ['narrow', 1440, gib, 1],
            ['idle', 1440, cap_bytes, 2], ['phone', 390, wideFree, 2]]) {
            await call('Emulation.setDeviceMetricsOverride', {width,height:1100,deviceScaleFactor:1,mobile:false});
            const idle = room_bytes === cap_bytes;
            const reserve = idle ? 0 : build_covered_bytes + wideFree - room_bytes;
            servedReading = {...base, walk:base.walk.slice(0, 1), move_revision:base.move_revision || 'free-band',
              cap:cap_bytes / gib, room:room_bytes / gib, taken:(cap_bytes - room_bytes) / gib,
              ram:{...base.ram, cap_bytes, room_bytes, build_covered_bytes:reserve, build_target_bytes:reserve,
                ...(idle && {queued_builds_bytes:0, build_tools_bytes:0, ci_bytes:0})}};
            await navigate('memory_live.html', false);
            const shown = await evaluate(`(() => {
              document.querySelector('.legend-box').open = false;
              const walk = document.querySelector('#walk');
              const box = element => element.getBoundingClientRect();
              const head = document.querySelector('.walk-head'), band = walk.querySelector('.walk-chart .queue-head');
              const title = band.querySelector('.queue-title'), bar = band.querySelector('.roomb');
              const free = band.querySelector('.free-amount'), column = walk.querySelector('.walk-table tr.queue-head .step');
              const middle = element => (box(element).top + box(element).bottom) / 2;
              const card = box(walk.closest('.card')), top = box(head).top - 12;
              const bottom = Math.max(...[...walk.querySelectorAll('.wait-first')].map(row => box(row).bottom)) + 4;
              const [words, count] = title.children, memory = band.querySelector('.track');
              return {text:free.textContent, title:title.textContent, labels:band.querySelectorAll('.free-amount').length,
                titleFits:words.scrollWidth <= words.clientWidth,
                offsets:[(middle(title) + middle(memory)) / 2, middle(column)].map(center => center - middle(band)),
                lines:box(memory).top >= box(title).bottom ? 2 : 1, amountOffset:middle(free) - middle(bar),
                countCut:box(count).width < count.scrollWidth - 1 || box(count).right > box(title).right + 1 || box(title).right > box(column.parentElement).left,
                trackLeft:box(memory).left, height:box(band).height,
                inside:free.classList.contains('in-bar'), left:box(free).left - box(bar).left, right:box(bar).right - box(free).right,
                barGap:box(bar).left - box(free).right,
                titleGap:Math.min(box(free).left, box(bar).left) - box(title).right,
                bands:[getComputedStyle(head).backgroundColor, getComputedStyle(band, '::before').backgroundColor],
                clip:{x:card.left + scrollX, y:top + scrollY, width:card.width, height:bottom - top, scale:1}};
            })()`);
            const detail = JSON.stringify(shown);
            assert.equal(shown.text, `Free ${(room_bytes / gib).toFixed(1)} GiB`);
            assert.ok(shown.title.startsWith('Waiting, in queue order') && !shown.countCut, detail);
            // On a phone the title words end in an ellipsis before the table. The count is never cut.
            assert.equal(shown.titleFits, width === 1440, detail);
            assert.ok(shown.lines === lines && (lines === 2 || shown.titleGap >= 6), detail);
            assert.ok(shown.labels === 1 && shown.height === (lines === 2 ? 60 : 44), detail);
            assert.ok([...shown.offsets, shown.amountOffset].every(offset => Math.abs(offset) <= 1), detail);
            assert.equal(shown.bands[0], shown.bands[1]);
            // The memory use does not move the tracks.
            trackLeft[name] = shown.trackLeft;
            if (name === 'idle') assert.equal(shown.trackLeft, trackLeft.wide, detail);
            if (shown.inside) assert.ok(Math.abs(shown.left - shown.right) <= 1 && shown.left >= 6, detail);
            else assert.ok(Math.abs(shown.barGap - 6) <= 1, detail);
            assert.equal(shown.inside, name === 'wide' || name === 'idle', detail);
            const shot = await call('Page.captureScreenshot', {format:'png',captureBeyondViewport:true,clip:shown.clip});
            const path = join(folder, `${name}.png`);
            await writeFile(path, Buffer.from(shot.data,'base64'));
            shots.push(path);
          }
          console.log(JSON.stringify({pass:true,proof:'Waiting band',shots}));
          break browserProof;
        }
        if (stepCountShot) {
          servedReading = readings.step_count;
          const held = servedReading.walk.find(row => row.between_steps);
          assert.equal(held.reserved, 10);
          await call('Emulation.setDeviceMetricsOverride', {width:1440,height:1100,deviceScaleFactor:1,mobile:false});
          await navigate('memory_live.html');
          const result = await evaluate(`(async () => {
            document.querySelector('.legend-box').open = false;
            const walk = document.querySelector('#walk');
            const tip = 'row:' + ${JSON.stringify(held.key)};
            const row = walk.querySelector('tr[data-tip="' + CSS.escape(tip) + '"]');
            const bar = walk.querySelector('.wrow[data-tip="' + CSS.escape(tip) + '"]');
            const name = bar.querySelector('.name');
            const done = row.querySelector('.done');
            await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
            const {left, top, right, bottom} = walk.closest('.running-card').getBoundingClientRect();
            const x = Math.floor(left + scrollX), y = Math.floor(top + scrollY);
            return {stage:row.querySelector('.place').textContent, reserve:bar.querySelector('.reserved-amount').textContent.trim(),
              name:name.textContent, done:done.textContent, width:innerWidth,
              dark:matchMedia('(prefers-color-scheme: dark)').matches,
              clip:{x,y,width:Math.ceil(right+scrollX)-x,height:Math.ceil(bottom+scrollY)-y,scale:1}};
          })()`);
          assert.equal(result.stage, 'step 2 of 4');
          assert.equal(result.reserve, '10.0 GiB');
          assert.equal(result.width, 1440);
          assert.ok(result.dark);
          const shot = await call('Page.captureScreenshot', {format:'png',captureBeyondViewport:true,clip:result.clip});
          const path = comparison ? resolve(comparison) : join(folder, 'step-count.png');
          await writeFile(path, Buffer.from(shot.data,'base64'));
          console.log(JSON.stringify({pass:true,path,...result}));
          break browserProof;
        }
        if (handlerTipProof) {
          await call('Emulation.setDeviceMetricsOverride', {width:1440,height:1100,deviceScaleFactor:1,mobile:false});
          const handlerTooltip = async reading => {
            servedReading = reading;
            await navigate('memory_live.html');
            const proof = await evaluate(`(() => {
              const mac = latest.walk.find(row => row.kind === 'mac-build');
              const key = 'row:' + mac.key;
              const row = document.querySelector('tr[data-tip="' + CSS.escape(key) + '"]');
              row.scrollIntoView({block:'center'});
              showTip(key, 0, 0, row);
              const tip = document.querySelector('#tip');
              const {left,top,width,height} = tip.getBoundingClientRect();
              return {text:tip.innerText, width:innerWidth, dark:matchMedia('(prefers-color-scheme: dark)').matches,
                clip:{x:left+scrollX,y:top+scrollY,width,height,scale:1}};
            })()`);
            assert.equal(proof.width, 1440);
            assert.ok(proof.dark);
            return proof;
          };
          const unknown = await handlerTooltip(readings.handler_tip_unknown);
          assert.match(unknown.text, /^handler · nextest\n/);
          assert.doesNotMatch(unknown.text, /(?:^|\n)Showrunner(?:\n|$)/);
          const sameStep = await handlerTooltip(readings.handler_tip_same_step);
          assert.match(sameStep.text, /^handler\n/);
          assert.match(sameStep.text, /\nShowrunner\nrelease\.service\n/);
          const compound = await handlerTooltip(readings.handler_tip_compound);
          assert.match(compound.text, /\nShowrunner\nrelease\.service · builds\n/);
          const proof = await handlerTooltip(readings.handler_tip);
          assert.match(proof.text, /^handler · Phase 56c pass 2 stage CPU\n/);
          assert.match(proof.text, /\nShowrunner\ncargo-liner\n/);
          assert.doesNotMatch(proof.text, /\n(?:Worker|Caller)\n/);
          assert.doesNotMatch(proof.text, /unregistered session/);
          const shot = await call('Page.captureScreenshot', {format:'png',captureBeyondViewport:true,clip:proof.clip});
          const output = join(folder, 'handler-tooltip-dark.png');
          await writeFile(output, Buffer.from(shot.data,'base64'));
          console.log(JSON.stringify({pass:true,shot:output}));
          break browserProof;
        }
        if (awsCostShots) {
          servedReading = liveAwsCostSource ? base : readings.aws_costs;
          await navigate('memory_live.html');
          const shots = approvedAwsCostShot ? await captureApprovedAwsCosts(evaluate, call)
            : await captureAwsCosts(evaluate, call, base.report.aws_costs.today);
          console.log(JSON.stringify({shots,output:folder}));
          break browserProof;
        }
        if (newItemProof || swapFocusProof || parentSpaceProof) {
          const checks = [
            [newItemProof, 'New item focus', () => checkNewItem(navigate, evaluate, call)],
            [swapFocusProof, 'Swap focus', () => checkSwapFocus(navigate, evaluate)],
            [parentSpaceProof, 'Parent Space', () => checkParentSpace(navigate, evaluate)],
          ];
          const proofs = {};
          for (const [enabled, name, check] of checks) {
            if (!enabled) continue;
            if (!focusProof) {
              await check();
              console.log(JSON.stringify({pass:true, proof:name}));
              break browserProof;
            }
            try {
              await check();
              proofs[name] = 'pass';
            } catch (error) {
              proofs[name] = String(error?.stack ?? error);
            }
          }
          assert.deepEqual(Object.keys(proofs), ['New item focus', 'Swap focus', 'Parent Space']);
          console.log(JSON.stringify({pass:true, proofs}));
          break browserProof;
        }
        if (runningTipProof) {
          await checkRunningTip(navigate, evaluate, call, desktopWidth);
          break browserProof;
        }
        if (waitingReasonsProof) {
          servedReading = readings.mac_wait_during_local_pressure;
          await call('Emulation.setEmulatedMedia', {features:[{name:'prefers-color-scheme',value:'dark'}]});
          await call('Emulation.setDeviceMetricsOverride', {width:1440,height:1100,deviceScaleFactor:1,mobile:false});
          await navigate('memory_live.html');
          const row = await evaluate(`(async () => {
            await document.fonts.ready;
            const chart = document.querySelector('.wrow.wait');
            chart.scrollIntoView({block:'center'});
            fitLabels();
            const notes = [...chart.querySelectorAll('[data-inline-wait-reason], [data-candidate-reasons]')];
            const cells = document.querySelector('tr.wait');
            const box = chart.getBoundingClientRect();
            const right = cells.getBoundingClientRect().right;
            // nate, 12-16 (L2918): a machine shows as its icon; read each icon as [name].
            const text = notes.map(note => {
              const words = note.cloneNode(true);
              words.querySelectorAll('[role=img]').forEach(icon => icon.replaceWith('[' + icon.getAttribute('aria-label') + ']'));
              return words.textContent;
            });
            return {text, fits:notes.every(note => note.scrollWidth <= note.clientWidth),
              width:innerWidth, scale:devicePixelRatio, dark:matchMedia('(prefers-color-scheme: dark)').matches,
              clip:{x:box.left + scrollX,y:box.top + scrollY,width:right - box.left,height:box.height,scale:1}};
          })()`);
          assert.deepEqual(row.text, ['[natedev] memory pressure', '[mac] busy']);
          assert.deepEqual([row.fits, row.width, row.scale, row.dark], [true, 1440, 1, true], JSON.stringify(row));
          const {data} = await call('Page.captureScreenshot', {format:'png',captureBeyondViewport:true,clip:row.clip});
          await writeFile(join(folder, 'waiting-reasons-dark.png'), Buffer.from(data, 'base64'));
          console.log(JSON.stringify({pass:true,...row}));
          break browserProof;
        }
        if (runningCardShots) {
          const gib = 1024 ** 3;
          const output = resolve(callerFolder);
          const remote = JSON.parse(await readFile(join(folder, 'running_card.json'), 'utf8'));
          const savedGuest = JSON.parse(await readFile(join(folder, 'running_card_guest.json'), 'utf8'));
          const savedPreparation = JSON.parse(await readFile(join(folder, 'running_card_preparation.json'), 'utf8'));
          const guest = savedGuest.walk.find(row => row.guest_run);
          const gpu = remote.walk.find(row => row.machine === 'hana-gpu');
          const scaler = remote.walk.find(row => row.machine === 'claude-aws');
          const measured = base.walk.find(row => row.queued && !row.ci && typeof row.used === 'number');
          assert.ok(guest && gpu && scaler && measured);
          const local = {...measured, name:'fixture: nextest', unit:'', showrunner:'', title:{unit:'',step:'nextest'},
            machine:'natedev', used:1, reserved:9, counted:10, vcpus:32, started_at:remote.read_at,
            progress:{kind:'NoProgress'}};
          const card = `document.querySelector('.running-card')`;
          const capHeight = `selector => {
            const style = getComputedStyle(document.querySelector(selector));
            const canvas = document.createElement('canvas').getContext('2d');
            canvas.font = [style.fontWeight, style.fontSize, style.fontFamily].join(' ');
            const size = canvas.measureText('H');
            return size.actualBoundingBoxAscent + size.actualBoundingBoxDescent;
          }`;
          async function save(name, selector) {
            const clip = await evaluate(`(() => {
              const boxes = [${selector}].map(element => element.getBoundingClientRect());
              const x = Math.floor(Math.min(...boxes.map(box => box.left)) + scrollX);
              const y = Math.floor(Math.min(...boxes.map(box => box.top)) + scrollY);
              return {x,y,width:Math.ceil(Math.max(...boxes.map(box => box.right)) + scrollX) - x,
                height:Math.ceil(Math.max(...boxes.map(box => box.bottom)) + scrollY) - y,scale:1};
            })()`);
            const shot = await call('Page.captureScreenshot', {format:'png',captureBeyondViewport:true,clip});
            await writeFile(join(output,name + '.png'), Buffer.from(shot.data, 'base64'));
          }
          await mkdir(output, {recursive:true});
          await call('Emulation.setDeviceMetricsOverride', {width:1440,height:1400,deviceScaleFactor:1,mobile:false});
          const reading = {...remote, waiters:[], held_places:[]};
          servedReading = {...reading, walk:[scaler, gpu, {...guest, started_at:remote.read_at - 30}, local]};
          await navigate('memory_live.html');
          await evaluate(`document.querySelector('.legend-box').open = false; document.fonts.ready.then(() => fitLabels())`);
          const testing = await evaluate(`['.wrow .amounts', '.walk-table .place'].map(selector =>
            [...document.querySelectorAll(selector)].some(element => element.textContent.trim() === 'testing'))`);
          assert.deepEqual(testing, [true, true]);
          const metrics = await evaluate(`(() => {
            const ratio = ${contrastRatio};
            const color = getComputedStyle(${card}).backgroundColor;
            const add = getComputedStyle(document.querySelector('.row-add'));
            const machine = getComputedStyle(document.querySelector('.walk-table .machine-icon.run'));
            const shadow = machine.boxShadow.match(/^[a-z]+\\([^)]*\\)/)?.[0];
            if (!shadow) throw new Error('The Running machine icon has no outline color.');
            const outlines = [
              ratio(add.borderTopColor, color, Number(add.opacity)),
              ratio(shadow, color, Number(machine.opacity)),
            ];
            const capHeights = ['.wrow .used-amount', '.wrow .reserved-amount'].map(${capHeight});
            return {outlines, capHeights};
          })()`);
          for (const ratio of metrics.outlines) assert.ok(ratio >= 3, `Control outline contrast is ${ratio}:1.`);
          assert.deepEqual(metrics.capHeights, [9, 9], 'Both memory readouts must have a 9 px cap height.');
          await save('running-card', card);

          const row = `document.querySelector('tr[data-tip="row:' + CSS.escape(${JSON.stringify(gpu.key)}) + '"]')`;
          const point = await evaluate(`(() => {
            const run = ${row};
            run.scrollIntoView({block:'center'});
            const box = run.querySelector('.duration').getBoundingClientRect();
            return {x:(box.left + box.right)/2,y:(box.top + box.bottom)/2};
          })()`);
          await call('Input.dispatchMouseEvent', {type:'mouseMoved', ...point});
          const actual = await evaluate(`(() => {
            const tip = document.querySelector('#tip');
            const box = tip.getBoundingClientRect(), rows = runningRowBounds('row:' + ${JSON.stringify(gpu.key)});
            const machine = tip.querySelector('.machine[data-machine="hana-gpu"]:not(.machine-icon)');
            const machineContrast = (${contrastRatio})(getComputedStyle(machine).color, getComputedStyle(tip.firstElementChild).backgroundColor);
            return {title:tip.querySelector('dt.title')?.textContent, visible:tip.classList.contains('on'),
              clear:box.bottom <= rows.top || box.top >= rows.bottom || box.right <= rows.left || box.left >= rows.right,
              machineContrast};
          })()`);
          const {machineContrast, ...tooltip} = actual;
          assert.deepEqual(tooltip, {title:'hana · test',visible:true,clear:true});
          assert.ok(machineContrast >= 4.5, `Tooltip machine name contrast is ${machineContrast}:1.`);
          await save('gpu-tooltip', `${card}, document.querySelector('#tip')`);

          const preparation = savedPreparation.walk.find(row => row.preparation_target === 'hana-gpu');
          assert.ok(preparation);
          servedReading = {...reading, walk:[{...preparation, started_at:remote.read_at - 90, reserved:0, counted:1}],
            ram:{...reading.ram,
            room_bytes:57 * gib, build_covered_bytes:0, queued_builds_bytes:gib}, cap:58};
          await navigate('memory_live.html');
          await evaluate(`document.querySelector('.legend-box').open = false; document.fonts.ready.then(() => fitLabels())`);
          const labels = await evaluate(`(() => {
            const row = document.querySelector('.walk-table tr[data-tip^="row:"]');
            return [row.querySelector('.step').textContent, row.querySelector('td.machine > span:last-child').textContent];
          })()`);
          assert.deepEqual(labels, ['hana · test', '→ hana-gpu']);
          const freeCapHeight = await evaluate(`(${capHeight})('.free-amount')`);
          assert.ok(freeCapHeight >= 9, `The Free readout cap height is ${freeCapHeight} px.`);
          await save('preparation', card);
          console.log(JSON.stringify({pass:true,output,width:1440,height:1400,scale:1,...metrics,freeCapHeight,machineContrast}));
          break browserProof;
        }
        if (killEveryRow) {
          const reading = readings.kill_running;
          const local = reading.walk.find(row => row.queued);
          const aws = reading.walk.find(row => row.scaler_run);
          const guest = reading.walk.find(row => row.guest_unconfirmed);
          const remote = readings.remote_verify_kill;
          const gpu = remote.walk.find(row => row.machine === 'hana-gpu');
          const mac = remote.walk.find(row => row.kind === 'mac-build');
          const ciLinux = remote.walk.find(row => row.machine === 'natedev' && row.ci_label);
          const ciMac = readings.step_ci.walk.find(row => row.kind === 'mac-build' && row.ci_label);
          assert.ok(local && aws && guest && gpu && mac && ciLinux && ciMac, 'The fixture needs each run type.');
          const rows = [
            {...local, key:'every-verify', started_at:fixtureTime - 660},
            {...aws, key:'every-aws', started_at:fixtureTime - 180},
            {...guest, key:'every-guest', started_at:fixtureTime - 120},
            {...gpu, key:'every-gpu', machine_name:'g6.2xlarge', started_at:fixtureTime - 100},
            {...mac, key:'every-mac', started_at:fixtureTime - 60},
            {...ciLinux, key:'every-ci-linux', started_at:fixtureTime - 55},
            {...ciMac, key:'every-ci-mac', started_at:fixtureTime - 45},
          ];
          const below = readings.outside_gate.outside_queue.find(row => row.pid === 8102);
          assert.ok(below, 'The fixture needs an outside test command.');
          assert.equal(below.kill_ref, aws.kill_ref);
          for (const row of [ciLinux, ciMac]) assert.equal(row.kill_ref, undefined);
          for (const row of [local, aws, guest, gpu, mac]) {
            assert.match(row.kill_ref ?? '', /^[a-f0-9]{64}$/);
            everyRowOffers[row.kill_ref] = {...killOffer, step:row.title.step};
          }
          const outsideBelow = {...below, kill_ref:'f'.repeat(64)};
          everyRowOffers[outsideBelow.kill_ref] = killOffer;
          servedReading = {...base, walk:rows, waiters:[], held_places:[], outside_queue:[outsideBelow],
            staff_names:{...reading.staff_names, ...remote.staff_names}};
          await call('Emulation.setDeviceMetricsOverride',{width:1440,height:1200,deviceScaleFactor:1,mobile:false});
          await navigate('memory_live.html');
          const readControls = () => evaluate(`(async () => {
            await refreshKill();
            return [...[...document.querySelectorAll('#walk tr[data-tip^="row:every-"]')].map(row => [
              row.dataset.tip, row.querySelector('.kill-run')?.getAttribute('aria-label') ?? null]),
              ...[...document.querySelectorAll('#outside-queue [data-kill-ref]')].map(row => [
                'outside:' + row.dataset.killRef.slice(0, 4), row.querySelector('.kill-run')?.getAttribute('aria-label') ?? null])];
          })()`);
          const result = await readControls();
          assert.deepEqual(result, [
            ['row:every-verify', 'Kill this run'], ['row:every-aws', 'Kill this run'],
            ['row:every-guest', 'Kill this run'], ['row:every-gpu', 'Kill this run'],
            ['row:every-mac', 'Kill this run'], ['row:every-ci-linux', null],
            ['row:every-ci-mac', null], ['outside:ffff', 'Kill this run']]);
          const target = await evaluate(`(() => {
            const control = document.querySelector('#outside-queue .kill-run');
            control.focus();
            const tip = document.querySelector('#kill-tip:not([hidden]) .copy-pid').previousElementSibling.textContent;
            control.click();
            const dialog = document.querySelector('#kill-dialog[open] #kill-pid').textContent.split(' ')[0];
            return {tip, dialog};
          })()`);
          assert.equal(target.dialog, String(everyRowOffers[outsideBelow.kill_ref].pid));
          assert.equal(target.tip, target.dialog, 'The Kill tooltip and confirmation must show the same PID.');
          const direct = readings.cloud.walk.find(row => row.kind === 'cloud');
          const placed = readings.mac_plain.walk.find(row => row.kind === 'mac-build');
          const unplaced = readings.mac_unplaced.walk.find(row => row.kind === 'mac-build');
          const unknown = readings.outside_unknown.outside_queue.find(row => !row.owner && row.pid !== below.pid);
          assert.ok(unplaced && unknown, 'The fixture needs an unplaced Mac run and an outside command without a caller.');
          assert.equal(direct.kill_ref, undefined);
          assert.equal(unplaced.kill_ref, undefined);
          assert.equal(readings.macroute_running.walk.find(row => row.kind === 'mac-build').kill_ref, undefined);
          for (const row of [placed, unknown]) {
            assert.match(row.kill_ref ?? '', /^[a-f0-9]{64}$/);
            everyRowOffers[row.kill_ref] = {handle:'a'.repeat(64), pid:row.pid, started_by:row.ci_label || 'Unknown',
              recipient_name:'', step:row.command || row.title.step, message:''};
          }
          servedReading = {...servedReading, walk:[...rows, {...direct, key:'every-cloud', started_at:fixtureTime - 35},
            {...placed, key:'every-placed', started_at:fixtureTime - 30},
            {...unplaced, key:'every-unplaced', started_at:fixtureTime - 20}],
            outside_queue:[below, unknown]};
          await navigate('memory_live.html');
          const withOffers = await readControls();
          assert.equal(withOffers.length, servedReading.walk.length + servedReading.outside_queue.length);
          for (const [name, button] of withOffers) {
            const available = !['row:every-ci-linux', 'row:every-ci-mac', 'row:every-unplaced', 'row:every-cloud'].includes(name);
            assert.equal(button, available ? 'Kill this run' : null, name);
          }
          const titles = await evaluate(`[...document.querySelectorAll('#walk tr[data-tip^="row:every-"] .kill')]
            .filter(cell => !cell.querySelector('.kill-run')).map(cell => cell.title)`);
          assert.deepEqual(titles, Array(4).fill('Kill is not available for this run yet'));
          assert.equal(await evaluate(`(() => {
            document.querySelector('#walk tr[data-tip="row:every-placed"] .kill-run').click();
            const hidden = document.querySelector('#kill-dialog').open &&
              getComputedStyle(document.querySelector('#kill-words')).display === 'none';
            document.querySelector('#kill-cancel').click();
            return hidden;
          })()`), true);
          killResults = [{...killedResult, reference:placed.kill_ref, stop:'Stop unconfirmed', reason:'Stop failed'}];
          assert.deepEqual(await readControls(), withOffers);
          assert.match(await evaluate(`document.querySelector('#walk tr[data-tip="row:every-placed"]').textContent`), /Stop failed/);
          killResults = [];
          await readControls();
          if (comparison) {
            const clip = await evaluate(`(() => {
              const top = document.querySelector('#walk').getBoundingClientRect();
              const rows = document.querySelectorAll('#walk tr[data-tip^="row:every-"]');
              const bottom = (${killRemoteShot} ? rows[rows.length - 1] : document.querySelector('#outside-queue'))
                .getBoundingClientRect();
              return {x:top.left+scrollX,y:top.top+scrollY,width:Math.max(top.width,bottom.width),
                height:bottom.bottom-top.top,scale:1};
            })()`);
            const shot = await call('Page.captureScreenshot',{format:'png',captureBeyondViewport:true,clip});
            await writeFile(resolve(comparison),Buffer.from(shot.data,'base64'));
          }
          console.log(JSON.stringify({pass:true, rows:result, withOffers}));
          break browserProof;
        }
        if (killVerifyShot) {
          const reading = readings.verify_calls;
          const local = reading.walk.find(row => row.queued && row.verify);
          assert.ok(local, 'The fixture needs a running Verify row.');
          const real = JSON.parse(await readFile(join(repo, 'scripts/build_queue/builds_page_real_rows.json'), 'utf8'));
          const gate = real.walk.find(row => row.queued && row.title.step === 'test affected');
          assert.ok(gate, 'The fixture needs a running gate row.');
          const verifyRow = {...local, key:'shot-verify', pid:killOffer.pid, kill_ref:killRef, started_at:fixtureTime - 660,
            name:'report: nextest', unit:'report', showrunner:'builds', title:{unit:'report',step:'nextest'},
            machine:'natedev', targets:['natedev'],
            progress:{kind:'RowProgress',phase:'testing',done:13,total:200,percent:6.5,unit:'tests'}};
          const gateRow = {...gate, key:'shot-gate', kill_ref:undefined, started_at:fixtureTime - 180};
          servedReading = {...base, walk:[verifyRow, gateRow], waiters:[], held_places:[], outside_queue:[],
            staff_names:{...real.staff_names, ...reading.staff_names}};
          await call('Emulation.setDeviceMetricsOverride',{width:1440,height:1200,deviceScaleFactor:1,mobile:false});
          await navigate('memory_live.html');
          const result = await evaluate(`(async () => {
            await refreshKill();
            const walk = document.querySelector('#walk');
            const verify = walk.querySelector('tr[data-tip="row:shot-verify"]');
            const gate = walk.querySelector('tr[data-tip="row:shot-gate"]');
            const button = verify.querySelector('.kill-run');
            const gateKill = gate.querySelector('td.kill');
            const unavailable = gateKill.title;
            // Copy the native tooltip text into the screenshot. Chrome captures only the page.
            showKillLabel(gateKill, unavailable);
            const gateLabel = gateKill.querySelector('.kill-state');
            gateKill.style.position = 'relative';
            gateLabel.style.cssText = 'position:absolute;right:12px;bottom:3px';
            fitLabels();
            await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
            const bounds = [verify, gate, ...walk.querySelectorAll('.wrow[data-run]')]
              .map(row => row.getBoundingClientRect());
            const top = Math.floor(Math.min(...bounds.map(box => box.top)));
            const bottom = Math.ceil(Math.max(...bounds.map(box => box.bottom)));
            const left = Math.floor(Math.min(...bounds.map(box => box.left)));
            const right = Math.ceil(Math.max(...bounds.map(box => box.right)));
            const label = gateLabel.getBoundingClientRect();
            const rowText = (key, row) => {
              const chart = walk.querySelector('.wrow[data-run="' + key + '"]');
              return [...chart.querySelectorAll('.row-label, .amounts'), ...row.cells].map(cell => cell.innerText.trim());
            };
            return {width:innerWidth,dark:matchMedia('(prefers-color-scheme: dark)').matches,
              verify:rowText('shot-verify', verify), gate:rowText('shot-gate', gate),
              button:button && !button.disabled && button.getClientRects().length ? button.getAttribute('aria-label') : null,
              gateButton:!!gate.querySelector('.kill-run'), unavailable,
              labelFits:label.left >= left && label.right <= right && label.bottom <= bottom,
              clip:{x:left+scrollX,y:top+scrollY,width:right-left,height:bottom-top,scale:1}};
          })()`);
          assert.equal(result.width,1440);
          assert.equal(result.dark,true);
          assert.ok(result.verify.includes('nextest'));
          assert.ok(result.gate.includes('test affected'));
          assert.equal(result.button,'Kill this run');
          assert.equal(result.gateButton,false);
          assert.equal(result.unavailable,'Kill is not available for this run yet');
          assert.ok(result.labelFits && result.clip.x + result.clip.width <= result.width, JSON.stringify(result));
          const path = comparison ? resolve(comparison) : join(folder,'after-kill-verify-dark.png');
          const shot = await call('Page.captureScreenshot',{format:'png',captureBeyondViewport:true,clip:result.clip});
          await writeFile(path,Buffer.from(shot.data,'base64'));
          console.log(JSON.stringify({pass:true,path,...result}));
          break browserProof;
        }
        if (guestMemoryProof || !focusedProof) {
          const local = {...readings.verify_calls.walk.find(row => row.queued && row.verify),
            machine:'natedev', unit:'natest', showrunner:'builds', title:{unit:'natest',step:'nextest'}};
          const guest = {...readings.guest_gate.walk.find(row => row.guest_run),
            unit:'queue', showrunner:'builds', title:{unit:'queue',step:'gate'}};
          const mac = readings.mac_three.walk.find(row => row.kind === 'mac-build' && row.unit === 'trunk' && !row.started_by);
          const awsWait = {...readings.cloud.waiters.find(row => row.kind === 'cloud'),
            unit:'admin-console', showrunner:'builds', title:{unit:'admin-console',step:'nextest'}};
          // An AWS run has one box, so the box memory is the memory of the run.
          const {guest_run: _guestRun, ...guestFields} = guest;
          const aws = {...guestFields, key:'proof-aws-run', scaler_run:{target:'claude-aws'}, machine:'claude-aws',
            unit:'testcut', title:{unit:'testcut',step:'test affected'}, used:2.5, vcpus:32, pid:3200};
          servedReading = {...base, staff_names:readings.verify_calls.staff_names,
            walk:[local, guest, mac, aws], waiters:[awsWait], held_places:[]};
          await call('Emulation.setDeviceMetricsOverride', {width:1440,height:1100,deviceScaleFactor:1,mobile:false});
          await navigate('memory_live.html');
          const rowCells = `(kind, index) => {
            const selector = '[data-tip="' + proofTip(kind,index) + '"]';
            const row = document.querySelector('.wrow' + selector);
            const table = document.querySelector('tr' + selector);
            const machine = table.querySelector('.machine-icon');
            const name = row.querySelector('.name');
            const owner = row.querySelector('.owner');
            return {name:name.textContent, owner:owner.textContent,
              unitColor:name.querySelector('.staff-name')?.dataset.colorText,
              ownerColor:owner.querySelector('.staff-name')?.dataset.colorText,
              machine:machine.dataset.machine,
              icons:[...machine.querySelectorAll('use')].map(use => use.getAttribute('href')),
              vcpus:table.querySelector('.vcpus')?.textContent ?? null,
              stage:table.querySelector('.place').textContent,
              text:row.querySelector('.amounts').textContent,
              memory:row.querySelector('.seg-remote, .seg-used')?.classList[1] || null,
              progress:!!row.querySelector('.row-progress')};
          }`;
          const memoryCells = `[0,1,2].map(index => (${rowCells})('row',index))`;
          const measured = await evaluate(memoryCells);
          const waiting = await evaluate(`(${rowCells})('wait',0)`);
          assert.deepEqual([...measured, waiting].map(({name,owner,unitColor,ownerColor}) =>
            [name,owner,unitColor,ownerColor]), [
            ['natest','builds','role.unit-director','role.showrunner'],
            ['queue','builds','role.unit-director','role.showrunner'],
            ['trunk','hana','role.unit-director','role.showrunner'],
            ['admin-console','builds','role.unit-director','role.showrunner'],
          ]);
          assert.deepEqual(measured.map(({machine,icons}) => [machine,...icons]), [
            ['natedev','#machine-linux'], ['mac-linux','#machine-apple','#machine-linux'], ['mac','#machine-apple'],
          ]);
          assert.deepEqual([...measured, waiting].map(row => row.vcpus), [String(local.vcpus),'8','12',null]);
          assert.deepEqual(measured.map(row => row.memory), ['seg-used','seg-remote','seg-remote']);
          assert.ok(measured[1].progress, 'The guest module counter has no progress bar.');
          assert.match(measured[1].text, /1\.5 GiB/);
          assert.equal(await evaluate(`document.querySelector('#machine-linux path').getAttribute('stroke')`), '#fff');
          const tooltipMemory = await evaluate(`[1,2].map(index => tooltipRows(proofTip('row',index), latest)
            .filter(row => ['Uses','Reading age','In queue cap'].includes(row.label))
            .map(({label,value}) => [label,value]))`);
          assert.deepEqual(tooltipMemory[0].map(([label]) => label), tooltipMemory[1].map(([label]) => label));
          // List 1086: the row memory bar shows the use; the tooltip keeps the reading age and the cap note.
          assert.deepEqual(tooltipMemory[0].map(([label]) => label), ['Reading age','In queue cap']);
          assert.deepEqual(tooltipMemory[0][1], ['In queue cap','no']);
          const awsMemory = await evaluate(`(${rowCells})('row',3)`);
          assert.deepEqual([awsMemory.memory, awsMemory.text], ['seg-remote', '2.5 GiB']);
          assert.deepEqual(await evaluate(`tooltipRows(proofTip('row',3), latest)
            .filter(row => ['Uses','Reading age','In queue cap','Started by'].includes(row.label))
            .map(({label,value}) => [label,value])`), [tooltipMemory[0][0], ['In queue cap','no']]);
          assert.deepEqual(await evaluate(`[...document.querySelectorAll('tr.wait td.machine .machine-icon.dim')]
            .map(icon => [icon.dataset.machine, ...[...icon.querySelectorAll('use')].map(use => use.getAttribute('href'))])`),
          [['aws','#machine-cloud']]);
          const clip = guestMemoryProof ? await evaluate(`(() => {
            const bounds = document.querySelector('#walk').closest('.card').getBoundingClientRect();
            return {x:bounds.left+scrollX,y:bounds.top+scrollY,width:bounds.width,height:bounds.height,scale:1};
          })()`) : null;
          const shot = clip && await call('Page.captureScreenshot', {format:'png',captureBeyondViewport:true,clip});
          const unavailable = await evaluate(`(() => {
            latest.walk[0].used = {kind:'RunUseUnavailable', reason:'memory.stat is missing'};
            latest.walk[1].used = {kind:'RunUseUnavailable'};
            delete latest.walk[1].read_at;
            latest.walk[2].used = {kind:'MacMemoryUnavailable'};
            fitLabels();
            return ${memoryCells};
          })()`);
          // A row with no memory sample keeps its Stage word.
          assert.deepEqual(unavailable.map(({text,memory,stage}) => [text,memory,stage]),
            [['',null,'—'],['testing',null,'testing'],['building',null,'building']]);
          assert.ok(!(await evaluate("document.querySelector('#walk').innerText")).includes('unavailable'),
            'A Builds row says unavailable.');
          const unavailableGuest = await evaluate(`(() => {
            const key = proofTip('row',1);
            const trigger = document.querySelector('tr[data-tip="' + key + '"] .machine-icon');
            const {left, top} = trigger.getBoundingClientRect();
            tips.show(key, left, top, trigger);
            const fields = Object.fromEntries([...document.querySelectorAll('#tip.on dt')]
              .map(label => [label.textContent, label.nextElementSibling.textContent]));
            hideTip();
            const {text,memory} = (${rowCells})('row',1);
            return {text,memory,fields};
          })()`);
          assert.equal(unavailableGuest.text, 'testing');
          assert.equal(unavailableGuest.memory, null);
          assert.equal(unavailableGuest.fields.Memory, undefined);
          assert.equal(unavailableGuest.fields['In queue cap'], 'no');
          assert.equal(unavailableGuest.fields.Uses, undefined);
          const unavailableAws = await evaluate(`(() => {
            latest.walk[3].used = {kind:'RunUseUnavailable', reason:'remote memory is unavailable'};
            delete latest.walk[3].read_at;
            fitLabels();
            return (${rowCells})('row',3);
          })()`);
          assert.deepEqual([unavailableAws.text, unavailableAws.memory, unavailableAws.stage],
            ['testing', null, 'testing']);
          assert.notEqual(unavailableAws.text, 'Used unavailable');
          if (guestMemoryProof) {
            // Save the same card with the missing memory labels.
            const unsampled = await call('Page.captureScreenshot', {format:'png',captureBeyondViewport:true,clip});
            await writeFile(join(folder, 'unsampled-dark.png'), Buffer.from(unsampled.data,'base64'));
          }
          // The chart names the missing sample even when Stage is unknown.
          const unknownAws = await evaluate(`(() => {
            delete latest.walk[3].progress;
            renderWalk(latest);
            fitLabels();
            return (${rowCells})('row',3);
          })()`);
          assert.deepEqual([unknownAws.text, unknownAws.memory, unknownAws.stage], ['no memory reading', null, '—']);
          await call('Emulation.setDeviceMetricsOverride', {width:800,height:1100,deviceScaleFactor:1,mobile:false});
          const compactBadges = await evaluate(`(() => {
            fitLabels();
            return [...document.querySelectorAll('#walk.tight td.machine > .machine-icon:last-child > .machine-badge')]
              .map(badge => {
                const icon = badge.parentElement;
                const cell = icon.parentElement;
                const padding = parseFloat(getComputedStyle(cell).paddingRight);
                const outset = badge.getBoundingClientRect().right - icon.getBoundingClientRect().right;
                return [icon.dataset.machine, outset > 0 && padding >= outset &&
                  badge.getBoundingClientRect().right <= cell.getBoundingClientRect().right];
              });
          })()`);
          assert.deepEqual(compactBadges, [['mac-linux',true],['claude-aws',true]],
            'Each SVG badge must fit in its compact Machine cell.');
          if (guestMemoryProof) {
            const path = join(folder, 'after-dark.png');
            await writeFile(path, Buffer.from(shot.data,'base64'));
            console.log(JSON.stringify({pass:true,shot:path,rows:[...measured, waiting]}));
            break browserProof;
          }
          await call('Emulation.setDeviceMetricsOverride', {width:1440,height:1100,deviceScaleFactor:1,mobile:false});
          await evaluate('fitLabels()');
        }
        if (killProof) {
          const source = structuredClone(base.walk.find(row => row.queued && !row.ci));
          source.progress = {kind:'RowProgress',phase:'testing',done:13,total:200,percent:6.5,unit:'tests'};
          const local = {...source,key:'kill-fixture',machine:'natedev',pid:killOffer.pid,
            name:'unit-board check',unit:'unit-board',kill_ref:killRef,started_at:fixtureTime - 660};
          const other = {...source,key:'research-fixture',machine:'natedev',pid:researchOffer.pid,
            name:'research nextest',unit:'research',kill_ref:researchRef,started_at:fixtureTime - 1200};
          servedReading = {...(killBothShot ? readings.outside_queue : base),
            psi:{some:0,full:0}, pressure:'none',
            walk:[other,local], waiters:[], outside_queue:killShot ? [] : outsideRows};
          await call('Page.addScriptToEvaluateOnNewDocument', {source:`(() => {
            const add = EventTarget.prototype.addEventListener;
            window.killReplies = [];
            EventTarget.prototype.addEventListener = function(type, listener, options) {
              if (type === 'submit' && this.id === 'kill-form') {
                return add.call(this, type, event => {
                  window.killSubmit = listener(event);
                  window.killReplies.push(window.killSubmit);
                }, options);
              }
              return add.call(this, type, listener, options);
            };
          })()`});
          await call('Emulation.setDeviceMetricsOverride',{width:1600,height:1200,deviceScaleFactor:1,mobile:false});
          if (!killStripProof) await navigate('memory_live.html');
          if (killCellProof || killStripProof) {
            const checkCell = async name => {
              const [row, column] = name;
              const refusal = 'The run or its stop route changed.';
              const unavailable = 'Kill is not available for this run yet';
              const pending = ['Stopping', false, ''];
              const failed = [`Not stopped: ${refusal}`, true, ''];
              const oldRecord = {...outsideStopped, kill_number:1, stop:'Stop unconfirmed', reason:'The stop is unconfirmed.'};
              const newRecord = {...killedResult, kill_number:1};
              const retry = name === 'D2-retry';
              const reference = row === 'C' || retry ? outsideRef : killRef;
              const cell = `document.querySelector('td[data-kill-ref="${reference}"]')`;
              const read = () => evaluate('refreshKill()');
              const display = () => evaluate(`(() => {
                const cell = ${cell};
                const label = cell.closest('tr').querySelector('.kill-state');
                return [label?.textContent ?? '', !!cell.querySelector('.kill-run'), cell.title];
              })()`);
              const submit = async () => {
                await evaluate(`${cell}.querySelector('.kill-run').click()`);
                const started = new Promise(resolve => server.once('kill-post', resolve));
                await evaluate(`(() => { document.querySelector('#kill-submit').click(); })()`);
                await started;
                return killPostReply;
              };
              const repeatAfterIncompleteReply = async () => {
                const again = new Promise(resolve => server.once('kill-post', resolve));
                killPostReply(incompleteReply);
                await again;
                assert.deepEqual(await display(), pending, `${name} after an incomplete reply`);
              };
              const showKilled = async () => {
                killPostReply(stoppingResult);
                await evaluate('window.killSubmit');
                killResults = [newRecord];
                await read();
                assert.deepEqual(await display(), [`Killed by you at ${killTime} · worker impl3 informed`, false, ''], name);
              };
              if (row === 'C') killResults = [oldRecord];
              await read();
              if (row === 'U') {
                // List 281: U1 undoes the held Kill; U2 lets it leave after the Undo time.
                killHoldSeconds = column === '1' ? 30 : 1;
                await evaluate(`${cell}.querySelector('.kill-run').click()`);
                await evaluate(`document.querySelector('#kill-submit').click()`);
                await evaluate(`new Promise(resolve => {
                  const shown = () => document.querySelector('[data-send-undo] button') ? resolve(true) : setTimeout(shown, 20);
                  shown();
                })`);
                const toast = await evaluate(`document.querySelector('[data-send-undo] span').textContent`);
                assert.equal(toast, `Kill ${killStep}.`, name);
                assert.deepEqual(await display(), ['Kill waits for Undo', false, ''], name);
                assert.equal(killPost.kill_number, '0');
                if (column === '1') {
                  await evaluate(`document.querySelector('[data-send-undo] button').click()`);
                  await evaluate('window.killSubmit');
                  await read();
                  assert.equal(killUndone, true, name);
                  assert.equal(killPostReply, undefined, 'An undone Kill reads no result.');
                  assert.deepEqual(await display(), ['', true, ''], name);
                  return;
                }
                await new Promise(resolve => server.once('kill-post', resolve));
                assert.deepEqual(await display(), pending, name);
                // An incomplete result changes nothing on the page, and the page reads the result again.
                await repeatAfterIncompleteReply();
                await showKilled();
                return;
              }
              if (row === 'R') {
                // Each reload reads the stored words. R1 refuses the Kill; R2 gives no reply before a reload; R3 accepts the Kill.
                const words = 'Use the next slot.';
                const openWords = run => evaluate(`(() => {
                  document.querySelector('td[data-kill-ref="${run}"] .kill-run').click();
                  return document.querySelector('#kill-words').value;
                })()`);
                const cancel = () => evaluate(`document.querySelector('#kill-cancel').click()`);
                const shownWords = async run => {
                  const shown = await openWords(run);
                  await cancel();
                  return shown;
                };
                const reload = async () => {
                  await navigate('memory_live.html');
                  await read();
                };
                const type = text => evaluate(`(() => {
                  const box = document.querySelector('#kill-words');
                  box.value = '${text}';
                  box.dispatchEvent(new Event('input', {bubbles:true}));
                })()`);
                await openWords(killRef);
                await type(words);
                if (column === '1') {
                  // Each restore records the run of the box that gets the pictures.
                  await evaluate(`(() => {
                    window.pictureRuns = [];
                    window.selectPastedPictures = () => () => ({restore:() => pictureRuns.push(killWordsRun)});
                    window.stagePastedPictures = (id, selection) => { window.returnPictures = selection().restore; };
                  })()`);
                }
                if (column === '2') {
                  await cancel();
                  await reload();
                  assert.equal(await openWords(killRef), words, 'A reload keeps the words that are not sent.');
                }
                const started = new Promise(resolve => server.once('kill-post', resolve));
                await evaluate(`document.querySelector('#kill-submit').click()`);
                await started;
                assert.equal(await evaluate(`document.querySelector('#kill-dialog').open`), false, name);
                assert.equal(await evaluate(`document.querySelector('#kill-closed').hidden`), true, 'A stored Kill shows no reason.');
                if (column === '2') {
                  const firstReply = killPostReply;
                  const again = new Promise(resolve => server.once('kill-post', resolve));
                  await reload();
                  await again;
                  firstReply(stoppingResult);
                  assert.equal(await shownWords(killRef), words, 'A reload keeps the words of a Kill with no reply.');
                  await openWords(killRef);
                  await type('Newer words.');
                  await cancel();
                  killPostReply(stoppingResult);
                  await evaluate(`new Promise(resolve => {
                    const look = () => sentKillWords.length ? setTimeout(look, 20) : resolve(true);
                    look();
                  })`);
                  assert.equal(await shownWords(killRef), 'Newer words.', 'An accepted Kill keeps newer words.');
                  await reload();
                  assert.equal(await shownWords(killRef), 'Newer words.', 'A reload keeps the newer words.');
                  return;
                } else {
                  killPostReply(column === '1' ? refusal : stoppingResult);
                  await evaluate('window.killSubmit');
                }
                if (column === '1') {
                  assert.equal(await openWords(killRef), words, name);
                  assert.equal(await evaluate(`document.querySelector('#kill-words').readOnly`), false, name);
                  await cancel();
                  await shownWords(outsideRef);
                  await evaluate('returnPictures()');
                  assert.deepEqual(await evaluate('pictureRuns'), [], 'The box of another run gets no pictures.');
                  await openWords(killRef);
                  assert.deepEqual(await evaluate('[...new Set(pictureRuns)]'), [killRef], 'The next dialog of the run gets its pictures.');
                  await cancel();
                  await reload();
                  assert.equal(await shownWords(killRef), words, 'A reload keeps the words of a refused Kill.');
                  // An upload that ends after Cancel gives an input event to the closed box.
                  await type(words + ' With a picture.');
                  assert.equal(await shownWords(killRef), words + ' With a picture.', 'The closed box keeps a late picture.');
                  await reload();
                  assert.equal(await shownWords(killRef), words + ' With a picture.', 'A reload keeps the late picture.');
                  assert.equal(await shownWords(outsideRef), '', 'The dialog of another run shows no words.');
                  assert.equal(await shownWords(killRef), words + ' With a picture.', 'The words stay with their run.');
                  return;
                }
                // The page that sent the Kill shows no Kill button for the run now. A reload shows the button again.
                await reload();
                assert.equal(await shownWords(killRef), '', 'A reload shows no words of an accepted Kill.');
                assert.equal(await evaluate(`sessionStorage.getItem('kill-words:' + location.pathname)`), null, name);
                return;
              }
              if (row === 'S') {
                // The browser stores no copy. S1 refuses the Kill; S2 accepts it; S3 loses each reply, and then refuses it.
                await evaluate(`Storage.prototype.setItem = () => {throw new DOMException('Full', 'QuotaExceededError');}`);
                // In this low window, the bottom of the dialog is at its limit before the reason makes the dialog taller.
                const bottomSpace = () => evaluate(`innerHeight - document.querySelector('#kill-dialog').getBoundingClientRect().bottom`);
                const setHeight = height => call('Emulation.setDeviceMetricsOverride', {width:1600,height,deviceScaleFactor:1,mobile:false});
                await evaluate(`${cell}.querySelector('.kill-run').click()`);
                const dialogHeight = await evaluate(`document.querySelector('#kill-dialog').offsetHeight`);
                await evaluate(`document.querySelector('#kill-cancel').click()`);
                await setHeight(dialogHeight + 120);
                await evaluate(`${cell}.querySelector('.kill-run').click()`);
                const openSpace = await bottomSpace();
                await evaluate(`document.querySelector('#kill-words').value = 'Use the next slot.'`);
                const dialog = () => evaluate(`[document.querySelector('#kill-dialog').open,
                  document.querySelector('#kill-words').value, document.querySelector('#kill-words').readOnly,
                  document.querySelector('#kill-cancel').disabled, document.querySelector('#kill-submit').disabled]`);
                const closedReason = () => evaluate(`(() => {
                  const status = document.querySelector('#kill-closed');
                  return status.hidden ? '' : status.textContent;
                })()`);
                const escape = async () => {
                  for (const type of ['keyDown', 'keyUp']) {
                    await call('Input.dispatchKeyEvent', {type, key:'Escape', code:'Escape', windowsVirtualKeyCode:27});
                  }
                };
                if (column === '3') await evaluate(`(() => {
                  // The outage page reads the health address again at an interval.
                  window.setInterval = window.proofSetInterval;
                  ${outageView}
                  const send = window.fetch;
                  window.fetch = (path, options) => {
                    if (options?.method !== 'POST') return send(path, options);
                    const headers = {...Object.fromEntries(new Headers(options.headers)), 'X-Attempt':consoleDown ? 'down' : 'after'};
                    const answer = send(path, {...options, headers});
                    return consoleDown ? Promise.reject(new TypeError('The connection broke.')) : answer;
                  };
                })()`);
                const started = new Promise(resolve => server.once('kill-post', resolve));
                await evaluate(`document.querySelector('#kill-submit').click()`);
                await started;
                if (column === '3') {
                  const [firstPost, firstRequest] = [killPost, killRequest];
                  const press = await evaluate(`new Promise(resolve => {
                    const look = () => shownPress() ? resolve(shownPress()) : setTimeout(look, 20);
                    look();
                  })`);
                  assert.match(press, /^Kill the run on “Builds”, with your words, at \d\d:\d\d \+\d\d\.\s+This browser keeps it and sends it when the console is back\.$/);
                  assert.deepEqual(await dialog(), [true, 'Use the next slot.', true, true, true], name);
                  // Only the request after the return of the console can get a reply.
                  const again = new Promise(resolve => {
                    server.on('kill-post', function repeated() {
                      if (killAttempt !== 'after') return;
                      server.off('kill-post', repeated);
                      resolve();
                    });
                  });
                  await evaluate('window.consoleDown = false');
                  await again;
                  assert.ok(firstRequest);
                  assert.deepEqual([killPost, killRequest], [firstPost, firstRequest], 'The page sends the same Kill again.');
                  await evaluate(`new Promise(resolve => {
                    const look = () => document.querySelector('#console-down').open ? setTimeout(look, 20) : resolve(true);
                    look();
                  })`);
                }
                for (let press = 0; press < 3; press += 1) await escape();
                assert.deepEqual(await dialog(), [true, 'Use the next slot.', true, true, true], name);
                assert.equal(await closedReason(), 'Sending your words. Keep this page open.', name);
                assert.ok(await evaluate(`[...document.querySelectorAll('.kill-buttons button')]
                  .every(button => Number(getComputedStyle(button).opacity) < 1)`), 'The buttons look off.');
                const waitSpace = await bottomSpace();
                await setHeight(1200);
                assert.ok(Math.abs(openSpace - 12) < 1, `The dialog opens at the bottom limit: ${openSpace}`);
                assert.ok(waitSpace > 11, `The buttons stay in the window: ${waitSpace}`);
                killPostReply(column === '2' ? stoppingResult : refusal);
                await evaluate('window.killSubmit');
                assert.equal(await closedReason(), '', 'The reason goes away at the reply.');
                if (column !== '2') {
                  assert.deepEqual(await dialog(), [true, 'Use the next slot.', false, false, false], name);
                  await escape();
                  assert.equal((await dialog())[0], false, 'Escape closes the dialog after the refusal.');
                } else assert.equal((await dialog())[0], false, name);
                return;
              }
              if (retry) {
                const firstReply = await submit();
                killResults = [oldRecord];
                await read();
                assert.deepEqual(await display(), [`Not stopped: ${oldRecord.reason}`, true, '']);
                const secondReply = await submit();
                assert.deepEqual(await display(), pending);
                await read();
                const readsBeforeLateReply = killReadCount;
                firstReply(new Error('The fixture refused the Kill with no reason.'));
                await evaluate('window.killReplies[0]');
                assert.deepEqual(await display(), pending);
                assert.equal(killReadCount, readsBeforeLateReply);
                killResults = [{...outsideStopped, stop:'Stopping',delivery:''}];
                await read();
                assert.deepEqual(await display(), pending);
                secondReply(killResults[0]);
                await evaluate('window.killReplies[1]');
                return;
              }
              if (name === 'B1') {
                const answer = await submit();
                answer(refusal);
                await evaluate('window.killSubmit');
                killRowListed = false;
                await read();
                killRowListed = true;
              }
              if (column !== '1') {
                await submit();
                if (column === '3') {
                  if (row === 'D') killResults = [newRecord];
                  killPostReply(name === 'B3' ? new Error('The fixture refused the Kill with no reason.') : refusal);
                  await evaluate('window.killSubmit');
                  if (row === 'B') await evaluate('renderReading(latest)');
                  if (row === 'A') assert.deepEqual(await display(), failed, 'A3 before the failed GET');
                }
              }
              if (row === 'A') killReadFailed = true;
              if (row === 'D') killResults = [newRecord];
              if (name === 'B3-no-offer') killOfferAvailable = false;
              await read();
              const expected = {
                A1:['', false, unavailable], A2:['', false, unavailable], A3:['', false, unavailable],
                B1:['', true, ''], B2:pending, B3:['Not stopped: The request failed.', true, ''],
                'B3-no-offer':[failed[0], false, unavailable],
                C1:[`Not stopped: ${oldRecord.reason}`, true, ''], C2:pending, C3:failed,
                D1:[`Killed by you at ${killTime} · worker impl3 informed`, false, ''],
                D2:[`Killed by you at ${killTime} · worker impl3 informed`, false, ''],
                D3:[`Killed by you at ${killTime} · worker impl3 informed`, false, ''],
              };
              const shown = await display();
              assert.deepEqual(shown, expected[name], name);
              if (killStripProof) return {reference, cell, label:shown[0], column};
              if (name === 'C1') {
                killResults = [{...oldRecord, reason:unavailable}];
                await read();
                assert.deepEqual(await display(), ['Last Kill refused', true, ''], 'Outside refusal with a fresh offer');
              }
              if (name === 'B2') assert.equal(killPost.kill_number, '0');
              if (name === 'C2') {
                assert.equal(killPost.kill_number, '1');
                killResults = [{...outsideStopped, stop:'Stopping',delivery:''}];
                await read();
                assert.deepEqual(await display(), pending);
                killPostReply(refusal);
                await evaluate('window.killSubmit');
                assert.deepEqual(await display(), pending, 'The saved Stopping record survives a late POST error.');
              } else if (name === 'B2') {
                // The page sends the same Kill again after an incomplete reply, so the server stops the run one time.
                const [firstPost, firstRequest] = [killPost, killRequest];
                await repeatAfterIncompleteReply();
                assert.ok(firstRequest);
                assert.deepEqual([killPost, killRequest], [firstPost, firstRequest]);
                await showKilled();
              } else if (column === '2') {
                killPostReply(stoppingResult);
                await evaluate('window.killSubmit');
              }
            };
            if (killStripProof) {
              const cells = ['B2','B3','C1','C2','C3','D1','D2','D3'];
              const actual = {}, expected = {};
              const readStrip = () => evaluate("document.querySelector('#kill-results').textContent");
              for (const name of cells) {
                killResults = [];
                killOfferAvailable = true;
                await navigate('memory_live.html');
                const {reference, cell, label, column} = await checkCell(name);
                const table = reference === outsideRef ? 'outside_queue' : 'walk';
                await evaluate(`renderReading({...latest, ${table}:latest.${table}.filter(row => row.kill_ref !== '${reference}')})`);
                await evaluate('refreshKill()');
                assert.equal(await evaluate(cell), null, name);
                const details = killResults[0] ?? killOffer;
                expected[name] = `${details.step} (pid ${details.pid}) · ${label}`;
                actual[name] = await readStrip();
                if (name[0] === 'B') {
                  killOfferAvailable = false;
                  await evaluate('refreshKill()');
                  expected[`${name} without offer`] = label;
                  actual[`${name} without offer`] = await readStrip();
                }
                if (column === '2') {
                  killPostReply(stoppingResult);
                  await evaluate('window.killSubmit');
                }
              }
              assert.deepEqual(actual, expected);
              console.log(JSON.stringify({pass:true, cells}));
            } else {
              // Each cell starts on a fresh page with the start state of the Kill fixture.
              const cells = {};
              for (const name of killCellProof) {
                killResults = [];
                retainedKillResults = [];
                killReadReferences = new Set();
                killReadFailed = false;
                killReadCount = 0;
                killRowListed = true;
                killOfferAvailable = true;
                killPost = undefined;
                killPostReply = undefined;
                killHoldSeconds = 0;
                killUndone = false;
                // The page stores its words when it closes. Each cell starts with none.
                await evaluate('killWords.clear(); sentKillWords.length = 0;');
                await navigate('memory_live.html');
                try {
                  await checkCell(name);
                  cells[name] = 'pass';
                } catch (error) {
                  cells[name] = String(error?.stack ?? error);
                }
              }
              console.log(JSON.stringify({pass:true, cells}));
            }
            break browserProof;
          }
          // List 1010: the rows of one merge test share one Kill. A CI run has one Kill and no recipient.
          const mergeRef = '1'.repeat(64), ciRef = '2'.repeat(64);
          const mergeWarning = 'This stops the whole merge test.', ciWarning = 'This cancels the whole CI run.';
          const openSharedRows = async () => {
            const aws = readings.kill_running.walk.find(row => row.scaler_run);
            const ci = readings.remote_verify_kill.walk.find(row => row.machine === 'natedev' && row.ci_label);
            assert.ok(aws && ci, 'The fixture needs an AWS row and a CI row.');
            // The merge run has its own PID. No row shows it.
            sharedOffers = {
              [mergeRef]:{...killOffer, handle:'3'.repeat(64), pid:3100001, step:'merge test', warning:mergeWarning,
                started_by:'natemerge, a unit director', recipient_name:'linus',
                message:`${killMessage('merge test', 3100001)} The merge stays stopped. To run it again: land_queue.py resume-group c-1`},
              [ciRef]:{handle:'4'.repeat(64), pid:3100004, started_by:'GitHub CI on hana-linux-2', recipient_name:'',
                step:'CI run', warning:ciWarning, message:killMessage('CI run', 3100004)},
            };
            killResults = [];
            retainedKillResults = [];
            killPost = killPostReply = undefined;
            servedReading = {...base, psi:{some:0,full:0}, pressure:'none', waiters:[], held_places:[], outside_queue:[],
              staff_names:{...base.staff_names, ...readings.kill_running.staff_names, ...readings.remote_verify_kill.staff_names},
              walk:[
                {...local, key:'merge-local', name:'unit-board test affected', title:{unit:'unit-board',step:'test affected'},
                  pid:3100002, kill_ref:mergeRef},
                {...aws, key:'merge-aws', pid:3100003, kill_ref:mergeRef, started_at:fixtureTime - 600},
                {...ci, key:'ci-run', pid:3100004, kill_ref:ciRef, started_at:fixtureTime - 300},
                local]};
            await navigate('memory_live.html');
            await evaluate('refreshKill()');
          };
          if (killSharedShot) {
            const paths = [];
            for (const [key, name, warning] of [['merge-aws', 'kill-merge-test-dark.png', mergeWarning],
              ['ci-run', 'kill-ci-run-dark.png', ciWarning]]) {
              await openSharedRows();
              const shown = await evaluate(`(() => {
                document.querySelector('.legend-box').open = false;
                for (const section of document.querySelectorAll('#leftovers, #swap, #report-charts')) section.hidden = true;
                document.body.style.paddingBottom = '520px';
                document.querySelector('#walk-title').scrollIntoView({block:'start'});
                document.querySelector('tr[data-tip="row:${key}"] .kill-run').click();
                const dialog = document.querySelector('#kill-dialog');
                const boxes = ['#walk-title', '#walk', '#kill-dialog'].map(part => document.querySelector(part).getBoundingClientRect());
                const left = Math.max(0, Math.min(...boxes.map(box => box.left)) - 8);
                const top = Math.max(0, Math.min(...boxes.map(box => box.top)) - 8);
                const right = Math.min(innerWidth, Math.max(...boxes.map(box => box.right)) + 8);
                const bottom = Math.max(...boxes.map(box => box.bottom)) + 8;
                return {open:dialog.open, warning:document.querySelector('#kill-effect').textContent,
                  clip:{x:left+scrollX,y:top+scrollY,width:right-left,height:bottom-top,scale:1}};
              })()`);
              assert.deepEqual([shown.open, shown.warning], [true, warning]);
              const shot = await call('Page.captureScreenshot',{format:'png',captureBeyondViewport:true,clip:shown.clip});
              paths.push(join(folder, name));
              await writeFile(paths.at(-1), Buffer.from(shot.data,'base64'));
            }
            console.log(JSON.stringify({pass:true,paths}));
            break browserProof;
          }
          if (killBothShot) {
            const width = 1600;
            const height = await evaluate(`(async () => {
              document.querySelector('.legend-box').open = false;
              await refreshKill();
              document.querySelector('[data-kill-ref="${outsideRef}"] .kill-run').click();
              return Math.max(1400, document.documentElement.scrollHeight);
            })()`);
            await call('Emulation.setDeviceMetricsOverride',{width,height,deviceScaleFactor:1,mobile:false});
            await evaluate('scrollTo(0, 0)');
            // The modal blocks pointer input. Show the Kill tip for the comparison image.
            const hoverTarget = 'tr[data-tip="row:kill-fixture"] .kill-run';
            const shown = await evaluate(`(() => {
              showKillTip(document.querySelector(${JSON.stringify(hoverTarget)}));
              const queue = document.querySelectorAll('.walk-table .kill-run');
              const outside = document.querySelectorAll('#outside-queue .kill-run');
              const dialog = document.querySelector('#kill-dialog');
              const box = dialog.getBoundingClientRect();
              return {queue:queue.length,outside:outside.length,open:dialog.open,
                belowTable:box.top >= document.querySelector('#outside-queue table').getBoundingClientRect().bottom,
                fits:box.top >= 0 && box.bottom <= innerHeight,
                label:[...document.querySelectorAll('#kill-tip dt, #kill-tip dd span')].map(part => part.textContent),
                dark:matchMedia('(prefers-color-scheme: dark)').matches,
                pressure:document.querySelector('#pill-t').textContent,height:document.documentElement.scrollHeight};
            })()`);
            assert.deepEqual(shown,{queue:servedReading.walk.length,outside:outsideRows.length,open:true,
              belowTable:true,fits:true,label:['Kill this run','PID',String(killOffer.pid)],dark:true,pressure:'no memory pressure',height});
            const shot = await call('Page.captureScreenshot',{format:'png',captureBeyondViewport:true,
              clip:{x:0,y:0,width,height,scale:1}});
            const path = comparison ? resolve(comparison) : join(folder,'kill-both-tables-dark.png');
            await writeFile(path,Buffer.from(shot.data,'base64'));
            console.log(JSON.stringify({pass:true,path,width,height}));
            break browserProof;
          }
          const confirmation = await evaluate(`(async () => {
            document.querySelector('.legend-box').open = false;
            for (const section of document.querySelectorAll('#leftovers, #swap, #report-charts')) section.hidden = true;
            document.body.style.paddingBottom = '520px';
            await refreshKill();
            document.querySelector('#walk-title').scrollIntoView({block:'start'});
            const control = document.querySelector('.kill-run');
            control.click();
            document.querySelector('#kill-words').value = 'Start it again after 21:50.';
            const rect = document.querySelector('#walk').getBoundingClientRect();
            const top = document.querySelector('#walk-title').getBoundingClientRect();
            const dialog = document.querySelector('#kill-dialog');
            const pop = dialog.getBoundingClientRect();
            const unit = dialog.querySelector('#kill-name strong [data-color-text="role.unit-director"]');
            return {
              icons:document.querySelectorAll('.walk-table .kill-run').length, icon:control.innerHTML,
              unavailable:document.querySelector('tr[data-tip="row:research-fixture"] .kill').title,
              labels:[...dialog.querySelectorAll('dt')].map(label => label.textContent),
              fields:[...dialog.querySelectorAll('dd')].map(field => field.textContent),
              unit:unit?.textContent, unitWeight:unit ? getComputedStyle(unit).fontWeight : '',
              preview:document.querySelector('#kill-message').textContent,
              warning:document.querySelector('#kill-warning').textContent,
              wordsLabel:document.querySelector('label[for="kill-words"]').textContent,
              clip:{x:Math.max(0,rect.left-8)+scrollX,y:Math.max(0,Math.min(top.top,pop.top)-8)+scrollY,
                width:Math.min(innerWidth,rect.right+8)-Math.max(0,rect.left-8),
                height:Math.max(rect.bottom,pop.bottom)+8-Math.max(0,Math.min(top.top,pop.top)-8),scale:1}
            };
          })()`);
          if (killShot) {
            const shot = await call('Page.captureScreenshot',{format:'png',captureBeyondViewport:true,clip:confirmation.clip});
            await writeFile(join(folder,'kill-dark.png'),Buffer.from(shot.data,'base64'));
            killResults = [killedResult];
            const killedClip = await evaluate(`(async () => {
              document.querySelector('#kill-dialog').close();
              await refreshKill();
              const walk = document.querySelector('#walk').getBoundingClientRect();
              const heading = document.querySelector('#walk-title').getBoundingClientRect();
              const left = Math.max(0,walk.left-8), top = Math.max(0,heading.top-8);
              return {x:left+scrollX,y:top+scrollY,width:Math.min(innerWidth,walk.right+8)-left,
                height:walk.bottom+8-top,scale:1};
            })()`);
            const killed = await call('Page.captureScreenshot',{format:'png',captureBeyondViewport:true,clip:killedClip});
            await writeFile(join(folder,'killed-row-dark.png'),Buffer.from(killed.data,'base64'));
            console.log(join(folder,'kill-dark.png'));
            console.log(join(folder,'killed-row-dark.png'));
          } else {
            assert.equal(confirmation.icons,1);
            assert.equal(confirmation.unavailable,'Kill is not available for this run yet');
            assert.deepEqual(confirmation.labels,['Run','Pid','Progress','Started by']);
            assert.deepEqual(confirmation.fields,
              ['unit-board · check','2712994 and its child processes','6.5% done after 11m','impl3, a worker of unit-board']);
            assert.equal(confirmation.unit,'unit-board');
            assert.equal(confirmation.unitWeight,'700');
            assert.equal(confirmation.preview,killOffer.message);
            assert.equal(confirmation.warning,killWarning(killOffer.recipient_name));
            assert.equal(confirmation.wordsLabel,killWordsLabel);
            const cancelRatios = await evaluate(`(() => {
              const root = document.documentElement, cancel = getComputedStyle(document.querySelector('#kill-cancel'));
              const ground = getComputedStyle(document.querySelector('#kill-dialog')).backgroundColor;
              const ratio = () => (${contrastRatio})(cancel.color, ground, Number(cancel.opacity));
              root.dataset.theme = 'contrast';
              const on = ratio();
              showKillWait({});
              const off = ratio();
              showKillWait(null);
              delete root.dataset.theme;
              return {on, off};
            })()`);
            assert.ok(cancelRatios.on >= 4.5, `The High contrast theme shows Cancel at ${cancelRatios.on}:1.`);
            assert.ok(cancelRatios.off < cancelRatios.on, 'Cancel looks off while the page waits for the Kill.');
            killResults = [{...killedResult,stop:'Run already ended',delivery:''}];
            assert.deepEqual(await evaluate(`(async () => {
              await refreshKill();
              return [document.querySelector('.kill-state').textContent, document.querySelectorAll('.walk-table .kill-run').length];
            })()`),['Run already ended',0]);
            killResults = [{...killedResult,delivery:''}];
            assert.equal(await evaluate(`(async () => {
              await refreshKill();
              return document.querySelector('.kill-state').textContent;
            })()`),`Killed by you at ${killTime} · Message pending`);
            const recordChecks = {};
            const checkRecord = async (name, reference, state) => {
              await evaluate('refreshKill()');
              recordChecks[name] = [killReadReferences.has(reference), await state()];
            };
            const nextKillPost = () => killPostReply ? Promise.resolve(killPost)
              : new Promise(resolve => server.once('kill-post', () => resolve(killPost)));
            let observedPost = 0;
            killResults = [];
            await evaluate('refreshKill()');
            const firstPost = observedPost++;
            const firstState = "document.querySelector('.walk-table .kill-state')?.textContent";
            const stripState = () => evaluate("document.querySelector('#kill-results').textContent");
            const firstStoppingText = `${killOffer.step} (pid ${killOffer.pid}) · Stopping`;
            assert.equal(await evaluate(`(() => {
              document.querySelector('#kill-submit').click();
              return ${firstState};
            })()`), 'Stopping');
            assert.deepEqual(await nextKillPost(), {reference:killRef,token:killToken,handle:killOffer.handle,
              words:'Start it again after 21:50.',kill_number:'0'});
            await checkRecord('first Kill before save',killRef,() => evaluate(firstState));
            await evaluate('renderReading({...latest,walk:latest.walk.filter(row => !row.kill_ref)})');
            assert.equal(await stripState(), firstStoppingText);
            killResults = [stoppingResult];
            await checkRecord('first saved Kill',killRef,stripState);
            killPostReply(stoppingResult);
            await evaluate(`window.killReplies[${firstPost}]`);
            servedReading = {...servedReading,walk:servedReading.walk.filter(row => !row.kill_ref)};
            const refresh = await evaluate(`(async () => {
              await refreshKill();
              return {interval:killRefreshSeconds,text:document.querySelector('#kill-results').textContent};
            })()`);
            assert.deepEqual(refresh,{interval:killRefreshSeconds,text:firstStoppingText});
            killResults = [killedResult];
            const returned = await evaluate(`(async () => {
              await pageRefresh.refresh(true);
              const early = document.querySelector('#kill-results').textContent;
              const read = refreshKill;
              let reply;
              refreshKill = () => reply = read();
              try {
                nextKillRead = performance.now();
                await pageRefresh.refresh(true);
                await reply;
                return {early,finished:document.querySelector('#kill-results').textContent};
              } finally {
                refreshKill = read;
              }
            })()`);
            assert.deepEqual(returned,{early:firstStoppingText,
              finished:`check (pid 2712994) · Killed by you at ${killTime} · worker impl3 informed`});
            assert.ok(outsideRef, 'The outside feed must publish a Kill reference for a registered owner.');
            killResults = [];
            killPost = killPostReply = undefined;
            const outside = await evaluate(`(async () => {
              await refreshKill();
              const control = document.querySelector('[data-kill-ref="${outsideRef}"] .kill-run');
              control.focus();
              const pid = document.querySelector('#kill-tip:not([hidden]) dd span')?.textContent;
              const copy = !!document.querySelector('#kill-tip .copy-pid svg');
              control.click();
              const dialog = document.querySelector('#kill-dialog');
              const box = dialog.getBoundingClientRect();
              const table = document.querySelector('#outside-queue table').getBoundingClientRect();
              const unit = dialog.querySelector('#kill-name strong [data-color-text="role.unit-director"]');
              return {icons:document.querySelectorAll('#outside-queue .kill-run').length, icon:control.innerHTML,
                pid, copy, last:control.closest('td') === control.closest('tr').lastElementChild,
                label:control.getAttribute('aria-label'), fields:[...dialog.querySelectorAll('dd')].map(field => field.textContent),
                unit:unit?.textContent, unitWeight:unit ? getComputedStyle(unit).fontWeight : '',
                labels:[...dialog.querySelectorAll('dt')].map(label => label.textContent),
                warning:document.querySelector('#kill-warning').textContent,
                wordsLabel:document.querySelector('label[for="kill-words"]').textContent,
                belowTable:box.top >= table.bottom, fits:box.top >= 0 && box.bottom <= innerHeight,
                preview:document.querySelector('#kill-message').textContent, submit:document.querySelector('#kill-submit').textContent};
            })()`);
            assert.deepEqual(outside,{icons:2,icon:confirmation.icon,pid:'8102',copy:true,last:true,label:'Kill this run',
              fields:['queue · gate.py','8102 and its child processes','5m','test, a worker of queue'],
              unit:'queue',unitWeight:'700',
              labels:['Run','Pid','Age','Started by'],warning:killWarning(outsideRow.owner),wordsLabel:killWordsLabel,
              belowTable:true,fits:true,preview:outsideOffers[outsideRef].message,submit:'Kill the run'});
            const outsideState = () => evaluate(`document.querySelector('[data-kill-ref="${outsideRef}"]')
              ?.closest('tr').querySelector('.kill-state')?.textContent`);
            const submitOutside = async () => {
              killPost = killPostReply = undefined;
              const index = observedPost++;
              const number = killResults.find(result => result.reference === outsideRef)?.kill_number ?? 0;
              const closed = await evaluate(`new Promise(resolve => {
                const dialog = document.querySelector('#kill-dialog');
                dialog.addEventListener('close', () => resolve(true), {once:true});
                document.querySelector('#kill-submit').click();
                if (dialog.open) resolve(false);
              })`);
              assert.equal(closed,true,'The Kill submit must close the dialog.');
              assert.equal(await outsideState(),'Stopping');
              assert.deepEqual(await nextKillPost(),
                {reference:outsideRef,token:killToken,handle:outsideOffers[outsideRef].handle,words:'',
                  kill_number:String(number)});
              return {answer:killPostReply, read:() => evaluate(`window.killReplies[${index}]`)};
            };
            const openOutsideKill = () => evaluate(`document.querySelector('[data-kill-ref="${outsideRef}"] .kill-run').click()`);
            const refusal = await submitOutside();
            refusal.answer('The run or its stop route changed.');
            await refusal.read();
            await evaluate('refreshKill()');
            assert.equal(await outsideState(),'Not stopped: The run or its stop route changed.');
            await openOutsideKill();

            const first = await submitOutside();
            const survived = {...outsideStopped,kill_number:1,stop:'Stop unconfirmed',delivery:'',
              reason:'Still running after Kill: pid 8105'};
            killResults = [survived];
            first.answer(survived);
            await first.read();
            await evaluate('refreshKill()');
            assert.equal(await outsideState(),'Not stopped: Still running after Kill: pid 8105');
            await openOutsideKill();

            const second = await submitOutside();
            assert.equal(await outsideState(),'Stopping');
            await evaluate('refreshKill()');
            assert.equal(await outsideState(),'Stopping');
            const secondStopping = {...outsideStopped,stop:'Stopping',delivery:''};
            killResults = [secondStopping];
            await checkRecord('saved retry',outsideRef,outsideState);
            const unconfirmed = {...secondStopping,stop:'Stop unconfirmed',reason:'The stop is unconfirmed.'};
            killResults = [unconfirmed];
            await checkRecord('unconfirmed with POST open',outsideRef,outsideState);
            await openOutsideKill();

            const third = await submitOutside();
            const retryStopped = {...outsideStopped,kill_number:3};
            const retryStopping = {...retryStopped,stop:'Stopping',delivery:''};
            killResults = [retryStopping];
            await evaluate('refreshKill()');
            second.answer('The request failed.');
            await second.read();
            assert.equal(await outsideState(),'Stopping','The earlier POST reply must leave the retry visible.');

            killResults = [];
            retainedKillResults = [retryStopped];
            await checkRecord('first read after expiry',outsideRef,outsideState);
            retainedKillResults = [unconfirmed];
            killResults = [retryStopped];
            await checkRecord('newer result with POST open',outsideRef,outsideState);
            retainedKillResults = [retryStopped];
            killResults = [];
            await checkRecord('normal GET empty after result',outsideRef,outsideState);
            third.answer(retryStopped);
            await third.read();
            await checkRecord('read after POST reply',outsideRef,outsideState);
            const stoppedText = `Killed by you at ${killTime} · worker test informed`;
            assert.deepEqual(recordChecks, {
              'first Kill before save':[false, 'Stopping'],
              'first saved Kill':[false, firstStoppingText],
              'saved retry':[false, 'Stopping'],
              'unconfirmed with POST open':[false, 'Not stopped: The stop is unconfirmed.'],
              'first read after expiry':[false, stoppedText],
              'newer result with POST open':[false, stoppedText],
              'normal GET empty after result':[false, stoppedText],
              'read after POST reply':[false, stoppedText],
            });
            servedReading = {...servedReading,outside_queue:outsideRows.filter(row => row.kill_ref !== outsideRef)};
            await evaluate('(async () => { window.render = renderReading; await pageRefresh.refresh(true); })()');
            assert.equal(await outsideState(),undefined);
            const unavailable = await evaluate(`(() => {
              const rows = latest.outside_queue.map(row => ({...row,kill_ref:undefined}));
              renderReading({...latest,outside_queue:rows});
              const row = document.querySelector('.outside-queue-row');
              return {label:row.querySelector('td.kill').title, icon:!!row.querySelector('.kill-run')};
            })()`);
            assert.deepEqual(unavailable,{label:'Kill is not available for this run yet',icon:false});
            await openSharedRows();
            const sharedDialog = key => evaluate(`(() => {
              const control = document.querySelector('tr[data-tip="row:${key}"] .kill-run');
              showKillTip(control);
              const pid = document.querySelector('#kill-tip:not([hidden]) dd span').textContent;
              control.click();
              const dialog = document.querySelector('#kill-dialog[open]');
              const shown = element => element.getClientRects().length > 0;
              const message = dialog.querySelector('#kill-message');
              const view = {pid, warning:dialog.querySelector('#kill-warning').innerText.trim(),
                labels:[...dialog.querySelectorAll('dt')].filter(shown).map(label => label.textContent),
                values:[...dialog.querySelectorAll('dd')].filter(shown).length,
                message:shown(message) ? message.textContent : null,
                words:[...dialog.querySelectorAll('#kill-words, label[for="kill-words"]')].map(shown)};
              dialog.querySelector('#kill-cancel').click();
              return view;
            })()`);
            const normalView = {pid:String(killOffer.pid), warning:killWarning(killOffer.recipient_name),
              labels:['Run','Pid','Progress','Started by'], values:4, message:killOffer.message, words:[true,true]};
            const mergeView = pid => ({pid, warning:`${mergeWarning} This message goes to ${sharedOffers[mergeRef].recipient_name}:`,
              labels:['Run','Started by'], values:2, message:sharedOffers[mergeRef].message, words:[true,true]});
            const ciView = {pid:'3100004', warning:ciWarning, labels:['Run','Started by'], values:2, message:null,
              words:[false,false]};
            // A normal offer after each shared offer shows all lines again.
            for (const [key, view] of [['merge-local', mergeView('3100002')], ['kill-fixture', normalView],
              ['ci-run', ciView], ['kill-fixture', normalView], ['merge-aws', mergeView('3100003')]]) {
              assert.deepEqual(await sharedDialog(key), view, key);
            }
            const mergeStates = `['merge-local', 'merge-aws'].map(key => {
              const row = document.querySelector('tr[data-tip="row:' + key + '"]');
              return [row.querySelector('.kill-state')?.textContent ?? '', !!row.querySelector('.kill-run')];
            })`;
            const bothStopping = [['Stopping',false],['Stopping',false]];
            assert.deepEqual(await evaluate(mergeStates), [['',true],['',true]]);
            assert.deepEqual(await evaluate(`(() => {
              document.querySelector('tr[data-tip="row:merge-aws"] .kill-run').click();
              document.querySelector('#kill-submit').click();
              return ${mergeStates};
            })()`), bothStopping);
            assert.deepEqual(await nextKillPost(), {reference:mergeRef,token:killToken,handle:sharedOffers[mergeRef].handle,
              words:'',kill_number:'0'});
            const mergeStopping = {...stoppingResult,reference:mergeRef,step:'merge test',pid:sharedOffers[mergeRef].pid};
            killResults = [mergeStopping];
            killPostReply(mergeStopping);
            await evaluate('window.killReplies[0]');
            assert.deepEqual(await evaluate(mergeStates), bothStopping, 'The saved record must show on both rows.');
            console.log(JSON.stringify({pass:true,proof:'Kill control'}));
          }
          break browserProof;
        }
        if (outsideQueueProof || !focusedProof) {
          const inspectOutside = () => evaluate(`(() => {
            const section = document.querySelector('#outside-queue');
            const targets = document.querySelector('#targets');
            const memory = document.querySelector('#barwrap').closest('.card');
            section.scrollIntoView({block:'center'});
            return {heading:section.querySelector('.section-head').textContent,
              targetsAtTop:targets.previousElementSibling?.matches('.pressure') && targets.nextElementSibling === memory,
              followsRunning:section.previousElementSibling?.matches('.running-card'),
              nextCard:section.nextElementSibling?.id,
              headers:Array.from(section.querySelectorAll('thead th:not(.row-action, .kill)'), cell => cell.textContent),
              pids:Array.from(section.querySelectorAll('.outside-queue-row > .row-action + .kill:last-child'), cell => cell.dataset.pid ?? '—'),
              actions:section.querySelectorAll('.outside-queue-row > .row-action > .row-add').length,
              rows:Array.from(section.querySelectorAll('.outside-queue-row'), row => ({
                cells:Array.from(row.querySelectorAll(':scope > :not(.row-action, .kill)'), cell => cell.textContent),
                color:row.querySelector('[data-color-text]')?.getAttribute('data-color-text'),
              })),
              emptyText:section.querySelector('#outside-queue-rows').textContent,
              visible:!section.hidden};
          })()`);
          const saveOutside = async name => {
            await evaluate("scrollTo(0, 0); document.querySelector('.legend-box').open = false;");
            const shot = await call('Page.captureScreenshot', {format:'png',captureBeyondViewport:false});
            await writeFile(join(folder, name), Buffer.from(shot.data, 'base64'));
          };
          servedReading = readings.outside_first;
          await navigate('memory_live.html');
          assert.deepEqual((await inspectOutside()).rows.map(row => row.cells[3]), ['—', '—']);
          servedReading = readings.outside_queue;
          await navigate('memory_live.html', false);
          const result = await inspectOutside();
          assert.equal(result.visible, true);
          assert.equal(result.heading, 'Tests outside the queue');
          assert.equal(result.targetsAtTop, true,
            'Target availability must follow the pressure pill and precede memory.');
          assert.equal(result.followsRunning, true, 'Tests outside the queue must follow Running.');
          assert.equal(result.nextCard, 'aws-costs', 'AWS costs must follow Tests outside the queue.');
          assert.deepEqual(result.headers, ['Command', 'Owner', 'Age', 'Current CPU', 'CPU total']);
          assert.deepEqual(result.pids, ['8112', '8102']);
          assert.equal(result.actions, result.rows.length, 'List 595: each run outside the queue has a New item button.');
          assert.deepEqual(result.rows, [
            {cells:['verify_cache_test.py', 'builds', '5m', '25%', '153 s'],
              color:'role.showrunner'},
            {cells:['gate.py', 'queue · test', '5m', '75%', '139 s'],
              color:'role.unit-director'},
          ]);
          assert.equal(await evaluate(`(() => {
            const row = document.querySelector('.outside-queue-row');
            const box = row.getBoundingClientRect();
            row.dispatchEvent(new PointerEvent('pointermove', {bubbles:true, pointerType:'mouse',
              clientX:box.left + 10, clientY:box.top + 10}));
            const values = [...document.querySelectorAll('#tip dd:not(.title)')];
            return values.length === 4 && values.every(cell => getComputedStyle(cell).textAlign === 'right');
          })()`), true);
          if (outsideQueueProof) {
            await evaluate('hideTip()');
            await saveOutside('i390-page-after-dark.png');
          }
          servedReading = {...readings.outside_queue, outside_queue:readings.outside_queue.outside_queue
            .filter(row => row.pid !== 8102)};
          await evaluate('pageRefresh.refresh(true)');
          assert.deepEqual((await inspectOutside()).pids, ['8112']);
          servedReading = readings.outside_empty;
          await evaluate('pageRefresh.refresh(true)');
          const empty = await inspectOutside();
          assert.equal(empty.visible, true);
          assert.equal(empty.emptyText, 'No test runs outside the queue now.');
          assert.deepEqual(empty.rows, []);
          servedReading = {...readings.outside_queue, outside_queue:[
            {command:'older_test.py', owner:'builds', pid:8112, cpu_seconds:153},
            {command:'missing_pid.py', owner:'builds', cpu_seconds:139},
          ]};
          await evaluate('pageRefresh.refresh(true)');
          const older = await inspectOutside();
          assert.deepEqual(older.pids, ['8112', '—']);
          assert.deepEqual(older.rows.map(row => row.cells.slice(2)),
            [['—', '—', '153 s'], ['—', '—', '139 s']]);
          if (outsideQueueProof) {
            if (beforePage) {
              servedReading = readings.outside_queue;
              await navigate('before.html');
              const before = await inspectOutside();
              assert.equal(before.rows.length, result.rows.length);
              assert.deepEqual(before.headers, []);
              await saveOutside('i390-page-before-dark.png');
            }
            console.log(JSON.stringify({pass:true, rows:result.rows.length}));
            break browserProof;
          }
        }
        if (ciServicesProof) {
          const live = JSON.parse(await readFile(comparison, 'utf8'));
          const service = live.walk.find(row => row.ci);
          const names = service?.ci_runners?.map(runner => runner.name) ?? live.ram.ci_services?.map(runner => runner.name);
          assert.deepEqual(names, ['hana-linux-1', 'hana-linux-2']);
          const gib = 1024**3;
          const ciServices = [{name:names[0], bytes:704*1024**2}, {name:names[1], bytes:16*1024**2}];
          const overhead = ciServices.reduce((total, runner) => total + runner.bytes, 0);
          const oldOverhead = live.ram.ci_bytes ?? live.ram.ci_services.reduce((total, runner) => total + runner.bytes, 0);
          const delta = overhead - oldOverhead;
          const cargo = {...structuredClone(base.walk.find(row => row.queued)),
            key:'ci-cargo-proof', name:'hana CI: nextest', queued:true, verify:null, pid:701002,
            ci_label:'hana CI · hana-linux-1', title:{unit:'', step:'hana CI · hana-linux-1'},
            unit:'', showrunner:'', caller:'', owner_text:'', name_parts:[], machine:'natedev',
            used:0.5, counted:0.5, reserved:0, started_at:live.read_at-45,
            progress:{kind:'RowProgress', phase:'testing', unit:'tests', done:17, total:22, percent:77.3}};
          const ram = {...live.ram, ci_bytes:0, ci_services:ciServices,
            build_tools_bytes:live.ram.build_tools_bytes + overhead - (live.ram.ci_bytes === undefined ? oldOverhead : 0),
            queued_builds_bytes:live.ram.queued_builds_bytes + gib/2,
            available_bytes:live.ram.available_bytes - delta - gib/2};
          const freeAfterSystem = Math.max(0, ram.available_bytes - ram.safety_covered_bytes - ram.swap_covered_bytes);
          ram.build_covered_bytes = Math.min(ram.build_target_bytes, freeAfterSystem);
          ram.build_missing_bytes = ram.build_target_bytes - ram.build_covered_bytes;
          ram.room_bytes = freeAfterSystem - ram.build_covered_bytes;
          ram.shortfall_bytes = ram.build_missing_bytes + ram.swap_missing_bytes + ram.safety_missing_bytes;
          ram.cap_bytes = ram.build_tools_bytes + ram.queued_builds_bytes + ram.build_covered_bytes + ram.room_bytes;
          servedReading = {...live, read_at:base.read_at, report_version:base.report_version, ram,
            cap:ram.cap_bytes/gib, room:ram.room_bytes/gib, shortfall:ram.shortfall_bytes/gib,
            walk:[...live.walk.filter(row => !row.ci && !row.ci_label), {...cargo, started_at:base.read_at-45}]};
          await call('Emulation.setEmulatedMedia', {features:[{name:'prefers-color-scheme',value:'dark'}]});
          await call('Emulation.setDeviceMetricsOverride', {width:1600,height:1100,deviceScaleFactor:1,mobile:false});
          await navigate('memory_live.html');
          const {cssContentSize} = await call('Page.getLayoutMetrics');
          await call('Emulation.setDeviceMetricsOverride', {width:1600,
            height:Math.ceil(cssContentSize.height),deviceScaleFactor:1,mobile:false});
          const proof = await evaluate(`(async () => {
            window.scrollTo(0, 0);
            await new Promise(resolve => requestAnimationFrame(resolve));
            const tools = document.querySelector('#s-tools');
            const box = tools.getBoundingClientRect();
            showTip('tools', box.left+box.width/2, box.top+box.height/2);
            const header = document.querySelector('#walk-title').getBoundingClientRect();
            const tipBox = document.querySelector('#tip').getBoundingClientRect();
            const serviceLabels = [...document.querySelectorAll('#tip dt')].filter(cell =>
              cell.textContent.startsWith('+ hana CI service ')).length;
            return {tooltip:tipText('tools', latest), barWidth:box.width, serviceLabels,
              headerClear:tipBox.bottom <= header.top || tipBox.right <= header.left || tipBox.left >= header.right,
              toolsRow:!!document.querySelector('#walk [data-tip="tools"]'),
              title:document.querySelector('#walk-title').textContent,
              rows:[...document.querySelectorAll('#walk .wrow[data-run]')].map(row => row.dataset.run),
              taken:document.querySelector('#tv-taken').textContent,
              totals:Object.fromEntries(tooltipRows('taken', latest).map(({label,value}) => [label,value])),
              serviceRow:!!document.querySelector('#walk td.kill') && Array.from(
                document.querySelectorAll('#walk td.kill')).some(cell => cell.dataset.pid === ${JSON.stringify(String(service?.pid))}),
              cargo:document.querySelector('tr[data-tip="row:ci-cargo-proof"] td.kill')?.dataset.pid,
              legend:!!document.querySelector('.legend [data-tip="ci"]')};
          })()`);
          assert.ok(proof.barWidth > 0);
          assert.equal(proof.serviceLabels, 2);
          assert.equal(proof.headerClear, true);
          assert.equal(proof.toolsRow, false);
          const statusRows = servedReading.walk.filter(row => row.kind === 'mac-unavailable');
          assert.equal(proof.title, `Running, in start order (${proof.rows.length-statusRows.length})`);
          const taken = memoryTenths(proof.totals.Builds)
            + memoryTenths(proof.totals['+ Build reserved'] ?? proof.totals['+ Full reserve']);
          assert.equal(memoryTenths(proof.totals.Taken), taken);
          // The user, 11-30 (List 891): the taken amount shows on the taken bar under the Memory bar.
          assert.equal(proof.taken, (taken/10).toFixed(1));
          assert.equal(proof.cargo, '701002');
          assert.equal(proof.serviceRow, false);
          assert.equal(proof.legend, false);
          assert.match(proof.tooltip[1], /hana CI service hana-linux-1  0\.7 GiB/);
          assert.match(proof.tooltip[1], /hana CI service hana-linux-2  <0\.1 GiB/);
          const shot = await call('Page.captureScreenshot', {format:'png'});
          await writeFile(join(folder, 'cisvc-dark.png'), Buffer.from(shot.data, 'base64'));
          console.log(JSON.stringify({pass:true, ...proof}));
          break browserProof;
        }
        if (buildToolsProof) {
          const ram = JSON.parse(await readFile(join(folder, 'legend_ram.json'), 'utf8'));
          const gib = 1024**3;
          Object.assign(ram, {ci_bytes: 0, python_tests_bytes: 0.25*gib, waiting_runs_bytes: 0.125*gib,
            other_build_tools_bytes: 0.125*gib});
          servedReading = {...base, ram};
          const views = [];
          for (const theme of ['dark', 'light']) {
            for (const width of [1600, 850, 390]) {
              await call('Emulation.setEmulatedMedia', {features:[{name:'prefers-color-scheme',value:theme}]});
              await call('Emulation.setDeviceMetricsOverride', {width,height:1100,deviceScaleFactor:1,mobile:false});
              await navigate('memory_live.html');
              const result = await evaluate(`(() => {
                const row = document.querySelector('.legend [data-tip="tools"]');
                row.scrollIntoView({block:'center'});
                const bounds = row.getBoundingClientRect();
                showTip('tools', (bounds.left + bounds.right) / 2, bounds.top + bounds.height / 2);
                const box = tip.getBoundingClientRect();
                const fields = Array.from(tip.querySelectorAll('dt')).map(label => {
                  const value = label.nextElementSibling;
                  return {label:label.textContent,value:value.textContent,
                    align:getComputedStyle(value).textAlign,right:value.getBoundingClientRect().right};
                });
                const left = Math.max(0, Math.min(box.left, bounds.left)-4);
                const right = Math.min(innerWidth, Math.max(box.right, bounds.right)+4);
                const top = Math.max(0, Math.min(box.top, bounds.top)-4);
                const bottom = Math.min(innerHeight, Math.max(box.bottom, bounds.bottom)+4);
                return {fields,amount:document.querySelector('#v-tools').textContent,
                  visible:[box,bounds].every(rect => rect.left >= 0 && rect.right <= innerWidth
                    && rect.top >= 0 && rect.bottom <= innerHeight),
                  clip:{x:left+scrollX,y:top+scrollY,width:right-left,height:bottom-top,scale:1}};
              })()`);
              const fields = result.fields.filter(field => field.label);
              assert.deepEqual(fields.map(({label,value}) => [label,value]), [['Build tools','2.0 GiB'],
                ['rust-analyzer','1.0 GiB'],['+ sccache','0.5 GiB'],['+ Python tests','0.3 GiB'],
                ['+ Waiting runs','0.1 GiB'],['+ Other build tools','0.1 GiB']]);
              assert.equal(result.amount, fields[0].value);
              assert.ok(result.visible && fields.every(field => field.align === 'right'
                && Math.abs(field.right-fields[0].right) < 1), JSON.stringify({theme,width,result}));
              views.push({theme,width});
              if (theme === 'dark' && width === 1600) {
                const shot = await call('Page.captureScreenshot', {format:'png',captureBeyondViewport:true,clip:result.clip});
                await writeFile(join(folder, 'builds-tools-split-dark.png'), Buffer.from(shot.data,'base64'));
              }
            }
          }
          console.log(JSON.stringify({pass:true,views}));
          break browserProof;
        }
        if (stepCallProof) {
          // nate, L1093: the Verify column is gone; the Step cell shows the command in parts in its tooltip.
          servedReading = readings.verify_calls;
          const views = [];
          for (const theme of ['dark', 'light']) {
            for (const width of [1600, 850, 390]) {
              await call('Emulation.setEmulatedMedia', {features:[{name:'prefers-color-scheme',value:theme}]});
              await call('Emulation.setDeviceMetricsOverride', {width,height:1100,deviceScaleFactor:1,mobile:false});
              await navigate('memory_live.html');
              const result = await evaluate(`(() => {
                const waiting = latest.waiters.find(row => row.verify);
                const mac = latest.walk.find(row => row.kind === 'mac-build' && row.verify);
                const key = 'wait:' + waiting.key;
                const chart = document.querySelector('.wrow[data-tip="' + key + '"]');
                const stepCell = document.querySelector('tr[data-tip="' + key + '"] th.step');
                if (innerWidth < 900) stepCell.scrollIntoView({block:'nearest',inline:'center'});
                const position = stepCell.getBoundingClientRect();
                const rowBounds = stepCell.closest('tr').getBoundingClientRect();
                const x = innerWidth >= 900 ? Math.min(innerWidth-200, rowBounds.right+220) : position.left+position.width/2;
                const read = selector => {
                  const tooltip = document.querySelector('#tip');
                  const tipBounds = tooltip.getBoundingClientRect();
                  const fields = Array.from(tooltip.querySelectorAll(selector)).map(label => {
                    const value = label.nextElementSibling;
                    const bounds = value.getBoundingClientRect();
                    return {label:label.textContent,value:value.textContent,align:getComputedStyle(value).textAlign,
                            right:bounds.right,group:value.classList.contains('group')};
                  });
                  const visible = tipBounds.left >= 0 && tipBounds.right <= innerWidth &&
                    tipBounds.top >= 0 && tipBounds.bottom <= innerHeight;
                  return {fields, visible, tipBounds};
                };
                showTip(key, x, position.top+15);
                const tooltip = document.querySelector('#tip');
                const role = '[data-color-text="role.unit-director"]';
                const titleStaff = tooltip.querySelector(role);
                const unitStaff = chart.querySelector('.name ' + role);
                const staffBounds = titleStaff?.getBoundingClientRect();
                const staffColor = titleStaff && getComputedStyle(titleStaff).color;
                const row = read('dt');
                const rowCaption = tooltip.querySelector('.caption')?.textContent;
                const staff = {title:titleStaff?.textContent,unit:unitStaff?.textContent,color:staffColor,
                  visible:staffBounds && staffBounds.width > 0 && staffBounds.left >= row.tipBounds.left
                    && staffBounds.right <= row.tipBounds.right && staffColor !== getComputedStyle(tooltip).color};
                showTip(stepCell.dataset.tip, x, position.top+15);
                const command = read('dt:not(.title, .section)');
                const commandTitle = tooltip.querySelector('dt.title')?.textContent;
                const sections = Array.from(tooltip.querySelectorAll('dt.section'), section => section.textContent);
                const bounds = command.tipBounds;
                const left = Math.max(0, chart.getBoundingClientRect().left-8);
                const top = Math.max(0, Math.min(bounds.top, rowBounds.top)-8);
                const right = Math.min(innerWidth, Math.max(bounds.right, rowBounds.right)+8);
                const bottom = Math.min(innerHeight, Math.max(bounds.bottom, rowBounds.bottom)+8);
                return {row:row.fields, rowVisible:row.visible, staff, rowCaption, stepTip:stepCell.dataset.tip,
                  verifyCells:document.querySelectorAll('.walk-table .verify').length,
                  command:command.fields, commandVisible:command.visible && position.left >= 0 && position.right <= innerWidth,
                  commandTitle, sections, waitingAbout:waiting.about,
                  macAbout:mac.about,
                  macFields:tooltipRows('row:' + mac.key, latest).map(({label,value}) => [label,value]),
                  facts:waiting.verify,clip:{x:left+scrollX,y:top+scrollY,width:right-left,height:bottom-top,scale:1}};
              })()`);
              assert.equal(result.verifyCells, 0, 'A Verify cell is still shown.');
              assert.equal(result.waitingAbout, 'Checks the workspace targets and runs the selected tests');
              assert.equal(result.macAbout, 'Runs the selected tests');
              assert.equal(result.rowCaption, result.waitingAbout);
              // List 1086: the call is only in the Step cell tooltip.
              assert.deepEqual(result.macFields.slice(1), [['',result.macAbout],['Caller','unregistered session'],
                ['Step','nextest'],['Folder','/Mac/hana']]);
              const {row, facts, staff} = result;
              assert.deepEqual([staff.title, staff.unit, staff.visible], ['builder', 'builder', true]);
              assert.equal(row.find(field => field.label === 'Runs on').value, 'natedev');
              assert.equal(row.find(field => field.label === 'Because').value, 'creates a Linux install');
              assert.equal(row.find(field => field.label === 'Step').value, `${facts.step} (${facts.position} of ${facts.total})`);
              assert.equal(facts.call, "verify final sample --local 'creates a Linux install'");
              assert.ok(!row.some(field => field.label === 'Call'), JSON.stringify(row));
              assert.ok(result.rowVisible && row.every(field => field.align === 'right'
                && Math.abs(field.right-row[0].right) < 1), JSON.stringify({theme,width,result}));
              assert.equal(result.stepTip, 'call:wait:' + readings.verify_calls.waiters.find(row => row.verify).key);
              assert.equal(result.commandTitle, facts.step);
              assert.deepEqual(result.sections, ['Command']);
              assert.deepEqual(result.command.map(({label, value}) => [label, value]), [
                ['Program','verify'],['Verb','final'],['Package','sample'],
                ['Current step',`${facts.step} (${facts.position} of ${facts.total})`],
                ['--local','creates a Linux install']]);
              assert.ok(result.commandVisible, JSON.stringify({theme,width,command:result.command}));
              views.push({theme,width,staffColor:staff.color});
              if (theme === 'dark' && width === 1600) {
                const shot = await call('Page.captureScreenshot',{format:'png',captureBeyondViewport:true,clip:result.clip});
                await writeFile(join(folder,'builds-step-call-dark.png'),Buffer.from(shot.data,'base64'));
              }
            }
          }
          console.log(JSON.stringify({pass:true,views}));
          break browserProof;
        }
        if (queueRowsProof || guestTipProof || !focusedProof) {
          // nate, 2026-11-21 and 2026-11-23: the unit starts the row with the showrunner under it. The Machine column
          // shows icons: one bright icon where a step runs, and one dim icon for each machine that can take a waiting step.
          // The gate checks these rows too; only --queue-rows takes the shot.
          // A fourth argument names a published page to shoot as the before view.
          // The good reading gives a live-like cap; the verify reading gives the rows and the staff names.
          const shootBefore = queueRowsProof && beforePage;
          const guestTipShot = join(folder, 'guesttip-dark-4.png');
          const reading = {...structuredClone(readings.good), staff_names:readings.verify_calls.staff_names};
          const rust = structuredClone(readings.verify_calls.walk.find(row => row.queued && row.verify));
          const waiting = structuredClone(readings.verify_calls.waiters.find(row => !row.verify));
          const mac = readings.mac_three.walk.find(row => row.kind === 'mac-build' && row.unit === 'trunk');
          Object.assign(rust, {unit:'natest',showrunner:'builds',machine:'natedev',caller:'test',
            title:{unit:'natest',step:'nextest'}});
          const {verify:_verify, ...unverified} = rust;
          const guest = {...unverified, key:'shot-guest', pid:rust.pid + 1, name:'queue: test all', unit:'queue', caller:'impl3',
            used:{kind:'RunUseUnavailable'},
            changes:'report/keep-all-long-tooltip-values-inside-the-builds-page-at-desktop-and-narrow-widths',
            machine:'mac-linux', machine_name:'mac-linux', guest_run:{target:'mac-linux',attempt:'82ba556d347749b08184ad3ab38ea22a'},
            targets:['natedev','mac-linux','hana-gpu'], runs_on:'natedev or mac-linux or hana-gpu', title:{unit:'queue',step:'test all'}};
          // admin-console is longer than every running label, so its widest word sets the label column.
          Object.assign(waiting, {unit:'admin-console',showrunner:'builds',caller:'impl3',
            title:{unit:'admin-console',step:'test affected'},targets:['natedev','hana-gpu']});
          const cloudWait = {...readings.cloud.waiters.find(row => row.kind === 'cloud'),
            key:'shot-aws-wait', targets:['aws']};
          const cloudOff = {...cloudWait, key:'shot-aws-off', targets:[], off_targets:['aws']};
          const ci = {key:'shot-ci',name:'hana CI',ci_label:'hana CI',queued:true,started_at:reading.read_at-120,
            machine:'natedev',used:0.5,reserved:0,counted:0.5};
          reading.walk = [rust, guest, mac, ci];
          reading.waiters = [waiting];
          reading.off_targets = ['mac', 'mac-linux', 'aws'];
          const runAgeMinutes = 3;
          const pacificTime = new Intl.DateTimeFormat('en-US', {
            timeZone:'America/Los_Angeles', hourCycle:'h23', hour:'2-digit', minute:'2-digit', timeZoneName:'short',
          });
          const clock = seconds => pacificTime.format(seconds * 1000);
          const runStart = reading.read_at - runAgeMinutes * 60;
          const keptUntil = clock(reading.read_at + 12 * 60);
          if (!shootBefore) {
            reading.move_revision = 'shot-queue';
            rust.started_at = runStart;
            waiting.place = 2;
            waiting.approved_move = {from_place:3, to_place:2, at:clock(reading.read_at - 60),
              by:'nate', words:'Move the admin-console test to place 2.', grant:false};
            waiting.move = {row_id:'shot-admin-console', movable:true, kept_before:1};
            reading.held_places = [{kind:'held', key:'proof-kept', unit:'admin-console',
              // List 834: the kept place of a gate run names its job, as the feed sends it, never "gate".
              position:1, failed_step:'test all', verify:'', step:'test all', kept_until:keptUntil,
              targets:['natedev','hana-gpu']}];
            reading.move_line = {revision:reading.move_revision, members:[waiting.move], kept_runs:['proof-kept']};
          }
          if (guestTipProof) {
            guest.started_at = reading.read_at - 4 * 60;
            reading.walk[2] = {...mac, started_at:reading.read_at - 3 * 60, read_at:reading.read_at};
            waiting.since = reading.read_at - 90;
            await call('Emulation.setTimezoneOverride', {timezoneId:'America/Los_Angeles'});
          }
          const navigateQueueRows = async width => {
            const showHandle = !shootBefore && width === 1440;
            servedReading = queueRowsProof && showHandle ? {...reading, waiters:[waiting,cloudWait,cloudOff]} : reading;
            // The narrow layout checks use the read-only view.
            queueFixture = showHandle ? servedReading : null;
            await navigate(shootBefore ? 'before.html' : 'memory_live.html');
            if (!shootBefore) await evaluate(`(async () => {
              // Use the natedev font for the layout checks on each machine.
              const walk = document.querySelector('#walk');
              walk.style.fontFamily = '"Noto Sans", ' + getComputedStyle(walk).fontFamily;
              await document.fonts.ready;
              fitLabels();
            })()`);
            if (showHandle) await waitForMoveHandle(evaluate, waiting.move.row_id);
          };
          const machineGraphics = {
            'natedev':['#machine-linux', null],
            'mac':['#machine-apple', null],
            'mac-linux':['#machine-apple', '#machine-linux'],
            'aws':['#machine-cloud', null],
            'claude-aws':['#machine-cloud', '#machine-linux'],
            'hana-gpu':['#machine-cloud', '⚡'],
          };
          const expectedIcon = name => [name, name, ...machineGraphics[name]];
          const runningIcon = name => [...expectedIcon(name), 'img', 'run'];
          const waitingIcons = names => names.map(name => [...expectedIcon(name), 'img', 'dim']);
          const offIcon = name => [`${name} (not available)`, ...expectedIcon(name).slice(1)];
          await call('Emulation.setEmulatedMedia', {features:[{name:'prefers-color-scheme',value:'dark'}]});
          // At 800 px the walk uses compact gaps. At 900 px the font metrics determine the gaps.
          let rows;
          for (const width of shootBefore ? [1440] : [1440, 900, 800]) {
            await call('Emulation.setDeviceMetricsOverride', {width,height:1100,deviceScaleFactor:1,mobile:false});
            await navigateQueueRows(width);
            rows = await evaluate(`(() => {
              const walk = document.querySelector('#walk');
              const name = row => row.querySelector('.name').textContent;
              const owner = row => row.querySelector('.owner').textContent;
              const chart = key => walk.querySelector('.wrow[data-tip="' + key + '"]');
              const table = key => walk.querySelector('tr[data-tip="' + key + '"]');
              const keys = [...latest.walk.map(row => 'row:' + row.key), 'wait:' + latest.waiters[0].key];
              const box = walk.closest('.card').getBoundingClientRect();
              const keptDeadline = table('held:proof-kept')?.querySelector('.duration');
              const handle = table(keys[4]).querySelector('.queue-grip');
              const placeNumber = document.createRange();
              if (handle) placeNumber.selectNodeContents(handle.nextSibling);
              const iconDetails = icon => [icon?.getAttribute('aria-label'), icon?.dataset.machine,
                icon?.querySelector('svg use')?.getAttribute('href'),
                icon?.querySelector('.machine-badge use')?.getAttribute('href') ?? icon?.getAttribute('data-badge')];
              const rowIcons = key => [...(table(key)?.querySelectorAll('td.machine .machine-icon') ?? [])].map(icon =>
                [...iconDetails(icon), icon.getAttribute('role'), ['run', 'dim', 'off'].find(state => icon.classList.contains(state))]);
              const sizes = selector => [...walk.querySelectorAll(selector)].map(icon => {
                const {width, height} = icon.getBoundingClientRect();
                return [width, height];
              });
              return {headers:[...walk.querySelectorAll('thead th:not(.row-action, .kill)')].map(${headerName}),
                tight:walk.classList.contains('tight'),
                keptDeadline:keptDeadline?.textContent,
                keptStep:table('held:proof-kept')?.querySelector('.step')?.textContent,
                keptNote:chart('held:proof-kept')?.textContent,
                runAge:table(keys[0]).querySelector('.duration').textContent,
                heading:walk.querySelector('.walk-chart .queue-title').firstElementChild.textContent,
                names:keys.map(key => [name(chart(key)),owner(chart(key)),table(key).querySelector('.step').textContent]),
                icons:keys.map(rowIcons),
                cloudIcons:rowIcons('wait:shot-aws-wait'),
                cloudOffIcons:rowIcons('wait:shot-aws-off'),
                iconSizes:sizes('td.machine .machine-icon'),
                badgeSizes:sizes('td.machine .machine-badge'),
                wrappedIcons:[...walk.querySelectorAll('tbody td.machine')].filter(cell =>
                  new Set([...cell.querySelectorAll('.machine-icon')].map(icon => Math.round(icon.getBoundingClientRect().top))).size > 1)
                  .map(cell => cell.closest('tr').dataset.tip),
                legend:[...document.querySelectorAll('#machine-key .key')].map(key =>
                  [key.lastChild.textContent, ...iconDetails(key.querySelector('.machine-icon'))]),
                colors:[chart(keys[0]),chart(keys[2]),chart(keys[4])].map(row => [
                  row.querySelector('.name [data-color-text]')?.dataset.colorText,
                  row.querySelector('.owner [data-color-text]')?.dataset.colorText]),
                handleFits:handle?.getBoundingClientRect().right <= placeNumber.getBoundingClientRect().left,
                machineColors:[...walk.querySelectorAll('tbody td.machine .machine')].map(icon => [icon.dataset.machine,
                  getComputedStyle(icon).color, getComputedStyle(icon.closest('tr')).color]),
                clip:{x:box.left+scrollX,y:box.top+scrollY,width:box.width,height:box.height,scale:1}};
            })()`);
            if (!shootBefore) {
              await assertRowCenters(evaluate);
              assert.deepEqual(rows.headers, runningHeaders);
              assert.deepEqual(rows.names, [['natest','builds','nextest'],
                ['queue','builds','test all'],['trunk','hana','nextest'],['hana CI','',''],
                ['admin-console','builds','test affected']]);
              assert.deepEqual(rows.icons, [[runningIcon('natedev')],[runningIcon('mac-linux')],[runningIcon('mac')],
                [runningIcon('natedev')],waitingIcons(waiting.targets)]);
              if (queueRowsProof && width === 1440) {
                assert.deepEqual(rows.cloudIcons, waitingIcons(cloudWait.targets));
                assert.deepEqual(rows.cloudOffIcons, cloudOff.off_targets.map(name => [...offIcon(name), 'img', 'off']));
              }
              const iconWidth = rows.tight ? 24 : 28;
              assert.ok(rows.iconSizes.every(([w,h]) => w === iconWidth && h === 24), 'A machine icon changed box size.');
              assert.ok(rows.badgeSizes.every(([w,h]) => w === 14 && h === 14), 'A symbol badge changed box size.');
              assert.deepEqual(rows.wrappedIcons, [], `A Machine icon row wraps at ${width} px.`);
              assert.deepEqual(rows.legend, Object.keys(machineGraphics).map(name =>
                [name, ...(reading.off_targets.includes(name) ? offIcon(name) : expectedIcon(name))]));
              assert.deepEqual(rows.colors, Array.from({length:3},()=>['role.unit-director','role.showrunner']));
              assert.equal(rows.heading, 'Waiting, in queue order');
              assert.equal(rows.runAge, `${runAgeMinutes}m`);
              assert.equal(rows.keptDeadline, `until ${keptUntil.split(' ', 1)[0]}`);
              assert.equal(rows.keptStep, 'test all');
              // The failed job is the Step cell, so the note does not repeat it (List 2696).
              assert.match(rows.keptNote, /its last run failed$/);
              assert.doesNotMatch(rows.keptNote, /\bgate\b/);
              if (width === 1440) assert.ok(rows.handleFits, 'The move handle covers the place number at 1440 px.');
              if (width !== 900) assert.equal(rows.tight, width === 800, `The walk at ${width} px has the wrong tight state.`);
              assert.deepEqual(rows.machineColors.filter(([, color, row]) => color === row).map(([name]) => name), [],
                'A Machine icon has no machine color.');
              const macColor = 'rgb(' + reading.colors.dark.machines.mac.slice(1).match(/../g)
                .map(part => parseInt(part, 16)).join(', ') + ')';
              assert.equal(rows.machineColors.find(([name]) => name === 'mac-linux')[1], macColor,
                'The mac-linux icon has no mac color.');
              if (width >= 900) {
                const pointer = await evaluate(`(() => {
                  const icon = document.querySelector('tr[data-tip="row:shot-guest"] .machine-icon');
                  icon.scrollIntoView({block:'center',inline:'nearest'});
                  const box = icon.getBoundingClientRect();
                  return {x:box.left + box.width/2, y:box.top + box.height/2};
                })()`);
                await call('Input.dispatchMouseEvent', {type:'mouseMoved', ...pointer});
                const hover = await evaluate(`(() => {
                  const tooltip = document.querySelector('#tip.on > .tip');
                  const box = tooltip.getBoundingClientRect();
                  const viewport = document.documentElement;
                  const labels = [...tooltip.querySelectorAll('dt')];
                  // nate, 12-16 (L2918): Runs on shows machine icons; read each icon by its name.
                  const shown = cell => cell.textContent || [...cell.querySelectorAll('[role=img]')]
                    .map(icon => icon.getAttribute('aria-label')).join(' ');
                  const fields = Object.fromEntries(labels.map(cell => [cell.textContent, shown(cell.nextElementSibling)]));
                  const card = document.querySelector('#walk').closest('.card').getBoundingClientRect();
                  const left = Math.min(card.left, box.left), top = Math.min(card.top, box.top);
                  const right = Math.max(card.right, box.right), bottom = Math.max(card.bottom, box.bottom);
                  return {fields,
                    visible:box.left >= 0 && box.right <= viewport.clientWidth
                      && box.top >= 0 && box.bottom <= viewport.clientHeight,
                    clip:{x:left+scrollX,y:top+scrollY,width:right-left,height:bottom-top,scale:1}};
                })()`);
                assert.equal(hover.fields.Changes, guest.changes);
                assert.equal(hover.fields.Showrunner, guest.showrunner);
                assert.equal(hover.fields['Runs on'], guest.machine);
                assert.ok(hover.visible, `The guest row tooltip is outside the viewport at ${width} px.`);
                if (guestTipProof && width === 1440) {
                  const shot = await call('Page.captureScreenshot', {format:'png',captureBeyondViewport:true,clip:hover.clip});
                  await writeFile(guestTipShot, Buffer.from(shot.data,'base64'));
                }
                await evaluate('hideTip()');
              }
              if (width === 1440) {
                const {guest_run:_guestRun, ...pending} = guest;
                pending.pid = {kind:'PidNotRecorded'};
                pending.vcpus = {kind:'UnknownCpuCount'};
                const guestStates = [
                  {...pending, guest_unconfirmed:'starting'},
                  {...pending, guest_unconfirmed:'not confirmed'},
                  guest,
                ];
                const guestCells = await evaluate(`(() => {
                  const data = latest;
                  const cells = ${JSON.stringify(guestStates)}.map(state => {
                    const reading = {...data, walk:data.walk.map(row => row.key === state.key ? state : row)};
                    runningRows = runningRowsFor(reading, true, performance.now());
                    renderWalk(reading);
                    const row = document.querySelector('tr[data-tip="row:shot-guest"]');
                    const machine = row.querySelector('td.machine');
                    return [machine.querySelector('.machine-icon.run')?.dataset.machine,
                      row.querySelector('td.machine-label').textContent.trim(),
                      row.querySelector('td.kill').dataset.pid ?? null, row.querySelector('td.vcpus').textContent];
                  });
                  runningRows = runningRowsFor(data, true, performance.now());
                  renderWalk(data);
                  return cells;
                })()`);
                assert.deepEqual(guestCells, [
                  ['mac-linux','mac-linux starting',null,'—'],
                  ['mac-linux','mac-linux not confirmed',null,'—'],
                  ['mac-linux','mac-linux',String(guest.pid),String(guest.vcpus)],
                ]);
              }
            }
            if (queueRowsProof) {
              const output = join(folder, shootBefore ? 'before.png' : width === 1440 ? 'after.png' : `after-${width}.png`);
              const shot = await call('Page.captureScreenshot', {format:'png',captureBeyondViewport:true,clip:rows.clip});
              await writeFile(output, Buffer.from(shot.data,'base64'));
              if (!shootBefore && width === 1440) {
                // The tooltip shows the move time. The row shows only the change of place.
                const movedRow = await evaluate(`(() => {
                  const card = document.querySelector('#walk').closest('.card');
                  const row = card.querySelector('.wrow.wait[data-tip="wait:' + latest.waiters[0].key + '"]');
                  return {text:card.innerText, note:row.innerText, moved:card.querySelectorAll('.moved, .move-mark, [data-tip^="moved:"]').length,
                    key:document.querySelector('#bump-key') !== null};
                })()`);
                assert.ok(!movedRow.text.includes(waiting.approved_move.at));
                assert.match(movedRow.note, /moved to place 2 from place 3/);
                assert.deepEqual([movedRow.moved, movedRow.key], [0, false], 'The Moved column or the bump mark is back.');
              }
            }
          }
          if (guestTipProof) {
            console.log(JSON.stringify({pass:true,shot:guestTipShot,captureClock:new Date(fixtureTime * 1000).toISOString()}));
            break browserProof;
          }
          // nate, 2026-11-23: a white bar showed at the right edge of the Running/Queued card. The other checks hide
          // scrollbars, so one more load shows them for the edge shot.
          await call('Emulation.setScrollbarsHidden', {hidden:false});
          try {
            await call('Emulation.setDeviceMetricsOverride', {width:1440,height:1100,deviceScaleFactor:1,mobile:false});
            await navigateQueueRows(1440);
            const scroll = await evaluate(`(() => {
              const box = document.querySelector('.walk-scroll');
              const card = box.closest('.card').getBoundingClientRect();
              return {clip:{x:card.right+scrollX-160,y:card.top+scrollY,width:160,height:card.height,scale:1}};
            })()`);
            if (queueRowsProof) {
              const shot = await call('Page.captureScreenshot', {format:'png',clip:scroll.clip});
              await writeFile(join(folder, shootBefore ? 'before-edge.png' : 'after-edge.png'), Buffer.from(shot.data,'base64'));
            }
            if (!shootBefore) {
              const pointer = await evaluate(`(() => {
                const style = document.createElement('style');
                style.textContent = 'html { overflow-y: scroll; } html::-webkit-scrollbar { width: 15px; }';
                document.head.append(style);
                const walk = latest.walk.map(row => row.key === 'shot-guest'
                  ? {...row, about:'This text checks the height of the tooltip. '.repeat(12), about_parts:undefined, changes:undefined}
                  : row);
                latest = {...latest, walk};
                const icon = document.querySelector('tr[data-tip="row:shot-guest"] .machine-icon');
                icon.scrollIntoView({block:'center', inline:'nearest'});
                const box = icon.getBoundingClientRect();
                return {x:box.left+box.width/2, y:box.top+box.height/2};
              })()`);
              await call('Input.dispatchMouseEvent', {type:'mouseMoved', ...pointer});
              const before = await evaluate(`(() => {
                const tip = document.querySelector('#tip.on > .tip');
                return {right:tip.getBoundingClientRect().right, left:tip.getBoundingClientRect().left,
                  overflow:tip.scrollHeight-tip.clientHeight};
              })()`);
              assert.equal(before.overflow, 0, 'The tall tooltip clips at the original viewport size.');
              await call('Emulation.setDeviceMetricsOverride', {width:390,height:300,deviceScaleFactor:1,mobile:false});
              const resized = await evaluate(`(async () => {
                await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
                const viewport = document.documentElement;
                const box = document.querySelector('#tip.on > .tip');
                return {box:box.getBoundingClientRect().toJSON(), viewport:{width:viewport.clientWidth,height:viewport.clientHeight},
                  innerWidth, overflow:box.scrollHeight-box.clientHeight, key:tips.key()};
              })()`);
              const {box, viewport} = resized;
              assert.equal(resized.key, 'row:shot-guest');
              assert.ok(before.right > viewport.width && box.left < before.left,
                'The tooltip did not move after resize with a stationary pointer.');
              assert.ok(resized.innerWidth > viewport.width, 'The proof needs a classic scrollbar.');
              assert.ok(box.left >= 8 && box.right <= viewport.width-8, 'The tooltip exceeds the visible width.');
              assert.ok(box.top >= 8 && box.bottom <= viewport.height-8,
                'The tooltip exceeds the visible height. ' + JSON.stringify(resized));
              assert.ok(resized.overflow > 0, 'The resized tooltip has no content below its visible area.');

              const clickTarget = await evaluate(`(() => {
                const row = document.querySelector('tr[data-tip="row:shot-guest"]');
                row.scrollIntoView({block:'center', inline:'nearest'});
                const bounds = row.getBoundingClientRect();
                const tip = document.querySelector('#tip.on > .tip').getBoundingClientRect();
                const left = Math.max(bounds.left, tip.left);
                const right = Math.min(bounds.right, tip.right);
                const top = Math.max(bounds.top, tip.top);
                const bottom = Math.min(bounds.bottom, tip.bottom);
                // The Step cell has its own call tooltip, so the click point is on a part of the row with the row tooltip.
                const y = (top+bottom)/2;
                const rowOnly = x => document.elementsFromPoint(x, y).find(element => !element.closest('#tip'))
                  ?.closest('[data-tip]') === row;
                const xs = Array.from({length:Math.max(0, Math.floor(right-left))}, (_, step) => left+step+0.5);
                const x = xs.find(rowOnly);
                const point = {x:x ?? (left+right)/2, y};
                // Each feed render makes a new row, so the document records a click on the row shown at that time.
                document.addEventListener('click', event => {
                  window.proofGuestClicked = event.target.closest('tr[data-tip="row:shot-guest"]') ? 'yes' : 'no';
                }, {capture:true, once:true});
                return {point, overlap:right>left && bottom>top && x !== undefined};
              })()`);
              assert.ok(clickTarget.overlap, 'The guest row does not overlap the current tooltip.');
              const rowPoint = clickTarget.point;
              const click = async point => {
                await call('Input.dispatchMouseEvent', {type:'mousePressed', ...point, button:'left', clickCount:1});
                await call('Input.dispatchMouseEvent', {type:'mouseReleased', ...point, button:'left', clickCount:1});
              };
              await click(rowPoint);
              assert.equal(await evaluate('window.proofGuestClicked'),
                'yes', 'The tooltip blocks the guest row click.');
              assert.equal(await evaluate('tips.key() ?? null'), null, 'The trigger click did not close the tooltip.');

              await click(rowPoint);
              assert.deepEqual(await evaluate("[tips.key(), getComputedStyle(document.querySelector('#tip')).pointerEvents]"),
                ['row:shot-guest', 'none'], 'The click should open a pointer-transparent tooltip.');
              await call('Input.dispatchKeyEvent', {type:'keyDown', key:'Escape', code:'Escape', windowsVirtualKeyCode:27});
              await call('Input.dispatchKeyEvent', {type:'keyUp', key:'Escape', code:'Escape', windowsVirtualKeyCode:27});
              assert.equal(await evaluate('Boolean(tips.key())'), false, 'Escape did not close the tooltip.');

              // nate, 11-30 (List 919): no bump mark exists at the compact or the wide width.
              for (const width of [800, 1440]) {
                await call('Emulation.setDeviceMetricsOverride', {width,height:1100,deviceScaleFactor:1,mobile:false});
                const marks = await evaluate(`(async () => {
                  setPaused(true);
                  await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
                  return document.querySelectorAll('#walk td.moved, #walk .move-mark').length;
                })()`);
                assert.equal(marks, 0, `The bump mark shows at ${width} px.`);
              }
            }
          } finally {
            queueFixture = null;
            await call('Emulation.setScrollbarsHidden', {hidden:true});
          }
          if (!shootBefore) {
            servedReading = readings.step_ci;
            await navigate('memory_live.html');
            const ciLabels = await evaluate(`(() => {
              const mac = latest.walk.find(row => row.kind === 'mac-build');
              return [['row', mac], ['wait', latest.waiters[0]]].map(([kind, row]) => {
                const tip = kind + ':' + row.key;
                const chart = document.querySelector('.wrow[data-tip="' + tip + '"]');
                return [chart.querySelector('.name').textContent, chart.querySelector('.owner').textContent,
                  tooltipHtml(tip, latest)];
              });
            })()`);
            for (const [name, small, tooltip] of ciLabels) {
              assert.equal(small, 'hana');
              assert.equal(name, 'CI nextest');
              assert.match(tooltip, /hana-mac-1 · test-hana/);
              assert.match(tooltip, /Showrunner/i);
            }
          }
          if (queueRowsProof) {
            console.log(JSON.stringify({pass:true,rows:rows.names}));
            break browserProof;
          }
          await call('Emulation.setDeviceMetricsOverride', {width:gateMode ? 1400 : 1600,height:1200,deviceScaleFactor:1,mobile:false});
        }
        if (machineFilterProof || !focusedProof) {
          const run = base.walk.find(row => row.queued && !row.ci);
          const wait = base.waiters.find(row => row.kind !== 'cloud');
          const machines = ['natedev', 'mac', 'mac-linux', 'hana-gpu'];
          const running = [...machines, 'aws', 'claude-aws'].map(machine =>
            ({...run, machine, key:machine, name:machine, targets:['natedev']}));
          const waiting = [
            ...machines.map(machine => ({...wait, place:undefined, key:machine, name:machine,
              machine:'natedev', targets:[machine], because:''})),
            {...wait, place:undefined, key:'either', name:'either', targets:['natedev', 'mac-linux'], because:''},
            {...wait, place:undefined, key:'fallback', name:'fallback', targets:[], machine:'mac-linux'},
            {...wait, place:undefined, key:'claude-aws', name:'claude_commands test affected',
              targets:['natedev', 'claude-aws'], because:'natedev: AWS is on',
              machine_waits:[{machine:'natedev', place:1, reason:'AWS is on'},
                {machine:'claude-aws', place:1, reason:'AWS slot'}]},
            {...wait, place:undefined, key:'busy', name:'busy', targets:['natedev'], because:'natedev: the target is busy'},
          ];
          const reading = {...base, walk:running, waiters:waiting,
            held_places:[{kind:'held', key:'mac-kept', unit:'sample', position:2,
              kept_until:'20:00', step:'test', targets:['mac']}],
            move_revision:undefined};
          const cases = [
            ['natedev', ['natedev'], [['wait:natedev', '1'], ['wait:either', '6'], ['wait:busy', '9']]],
            ['mac', ['mac', 'mac-linux'],
              [['held:mac-kept', '2'], ['wait:mac', '3'], ['wait:mac-linux', '4'], ['wait:either', '6'], ['wait:fallback', '7']]],
            ['cloud', ['hana-gpu', 'aws', 'claude-aws'],
              [['wait:hana-gpu', '5'], ['wait:claude-aws', '8']]],
          ];
          const allWaiting = [['wait:natedev', '1'], ['held:mac-kept', '2'], ['wait:mac', '3'],
            ['wait:mac-linux', '4'], ['wait:hana-gpu', '5'], ['wait:either', '6'], ['wait:fallback', '7'], ['wait:claude-aws', '8'],
            ['wait:busy', '9']];
          const filterCenters = `(() => {
            const bounds = selector => document.querySelector(selector).getBoundingClientRect();
            const group = bounds('#machine-filter'), machine = bounds('#walk thead .machine'), title = bounds('#walk-title');
            const scroll = document.querySelector('.walk-scroll');
            const {paddingLeft, paddingRight} = getComputedStyle(scroll);
            const box = scroll.getBoundingClientRect();
            const left = box.left + parseFloat(paddingLeft);
            const right = box.left + scroll.clientWidth - parseFloat(paddingRight);
            const gap = parseFloat(getComputedStyle(document.querySelector('.walk-head')).columnGap);
            const machineCenter = machine.left + machine.width / 2;
            const center = Math.max(title.right + gap + group.width / 2, Math.min(machineCenter, right - group.width / 2));
            const buttons = [...document.querySelectorAll('#machine-filter button')].map(button => {
              const {left, right} = button.getBoundingClientRect();
              return {left, right};
            });
            return {group:group.left + group.width / 2, machine:machineCenter, center,
              titleOffset:group.top + group.height / 2 - title.top - title.height / 2,
              buttons, left, right};
          })()`;
          const checkCenters = (positions, label) => {
            assert.ok(Math.abs(positions.group - positions.center) <= 1 && Math.abs(positions.titleOffset) <= 1,
              `${label}: ${JSON.stringify(positions)}`);
          };
          const checkMachineColumn = ({group, machine}, label) => {
            const center = (group[0] + group[1]) / 2;
            assert.ok(center >= machine[0] && center <= machine[1],
              `${label}: group center ${center}, Machine column ${machine.join(' to ')}`);
          };
          const checkButtonEdges = ({buttons, left, right}, label) => {
            assert.equal(buttons.length, 3);
            for (const button of buttons) {
              assert.ok(button.left >= left - 0.1 && button.right <= right + 0.1,
                `${label}: ${JSON.stringify({button, left, right})}`);
            }
          };
          for (const width of [1440, 800, 640]) {
            await call('Emulation.setDeviceMetricsOverride', {width,height:1200,deviceScaleFactor:1,mobile:false});
            servedReading = reading;
            await navigate('memory_live.html', false);
            const localButton = await evaluate(`(() => {
              const button = document.querySelector('[data-machine-filter=natedev]');
              return [button.getAttribute('aria-label'), button.title];
            })()`);
            assert.deepEqual(localButton, ['natedev', 'natedev']);
            const state = selected => evaluate(`(() => {
              const buttons = [...document.querySelectorAll('#machine-filter button')];
              const selected = ${JSON.stringify(selected)};
              if (selected) buttons.find(button => button.dataset.machineFilter === selected).click();
              const table = document.querySelector('#walk table');
              const rows = selector => [...table.querySelectorAll(selector)];
              const running = rows('tr[data-tip^="row:"]').map(row => row.dataset.tip.slice(4));
              const waiting = rows('tr:is([data-tip^="wait:"], [data-tip^="held:"])')
                .map(row => [row.dataset.tip, row.querySelector('.place').textContent]);
              const filter = document.querySelector('#machine-filter');
              if (!filter) throw new Error('The machine filter is missing.');
              const group = filter.getBoundingClientRect();
              const title = document.querySelector('#walk-title').getBoundingClientRect();
              const machine = table.querySelector('thead .machine').getBoundingClientRect();
              const head = document.querySelector('.walk-head').getBoundingClientRect();
              const tokens = document.querySelector('.walk-tokens').getBoundingClientRect();
              const positions = ${filterCenters};
              const geometry = {group:[group.left, group.right], machine:[machine.left, machine.right],
                titleRight:title.right, tokens:[tokens.left, tokens.top], headRight:head.right};
              return {running, waiting, pressed:buttons.map(button => button.getAttribute('aria-pressed')),
                aligned:Math.abs(positions.group - positions.center) <= 1 && Math.abs(positions.titleOffset) <= 1,
                fits:group.left >= title.right && group.right <= head.right + 1
                  && (group.right <= tokens.left || group.bottom <= tokens.top), geometry, positions};
            })()`);
            const check = async (click, active, runs, waits) => {
              const expected = {running:runs, waiting:waits,
                pressed:cases.map(([name]) => String(name === active)), aligned:true, fits:true};
              const {geometry, positions, ...shown} = await state(click);
              const label = `Machine filter at ${width} px: ${active || 'all'}`;
              assert.deepEqual(shown, expected, `${label} ${JSON.stringify(geometry)}`);
              checkButtonEdges(positions, label);
              if (width === 1440) checkMachineColumn(geometry, label);
            };
            const allRunning = running.map(row => row.key);
            await check('', '', allRunning, allWaiting);
            if (width === 640) {
              assert.equal(await evaluate("document.querySelector('.walk-head').classList.contains('tokens-below')"), true);
            }
            for (const [name, runs, waits] of cases) await check(name, name, runs, waits);
            await check('cloud', '', allRunning, allWaiting);
            const [mac, macRuns, macWaits] = cases[1];
            await check(mac, mac, macRuns, macWaits);
            servedReading = {...reading, read_at:reading.read_at + 1,
              walk:[...running, {...running[1], key:'new-mac'}]};
            await evaluate('pageRefresh.refresh(true)');
            await check('', mac, [...macRuns, 'new-mac'], macWaits);
          }
          await call('Emulation.setDeviceMetricsOverride', {width:600,height:1200,deviceScaleFactor:1,mobile:false});
          servedReading = {...reading, walk:running.map(row => ({
            ...row, unit:'report', title:{unit:'report', step:'check the Builds page and the platform target table'},
          }))};
          await navigate('memory_live.html', false);
          const scroll = await evaluate(`(async () => {
            await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
            const box = document.querySelector('.walk-scroll');
            box.scrollLeft = 0;
            const before = ${filterCenters};
            box.scrollLeft = box.scrollWidth;
            await new Promise(resolve => requestAnimationFrame(resolve));
            return {before, after:${filterCenters}, distance:box.scrollLeft, width:innerWidth};
          })()`);
          assert.equal(scroll.width, 600);
          assert.ok(scroll.distance > 0, 'The walk must scroll sideways at 600 px.');
          checkCenters(scroll.before, 'Before scrolling');
          checkCenters(scroll.after, 'After scrolling');
          checkButtonEdges(scroll.before, 'Before scrolling at 600 px');
          checkButtonEdges(scroll.after, 'After scrolling at 600 px');
          assert.ok(Math.abs(scroll.before.machine - scroll.after.machine - scroll.distance) <= 1);

          // The table moves with the cap only when the walk has space beside the table.
          await call('Emulation.setDeviceMetricsOverride', {width:1800,height:1200,deviceScaleFactor:1,mobile:false});
          await call('Emulation.setEmulatedMedia', {features:[
            {name:'prefers-color-scheme',value:'dark'}, {name:'prefers-reduced-motion',value:'no-preference'},
          ]});
          servedReading = {...reading, waiters:waiting.filter(row => row.key !== 'claude-aws')};
          await navigate('memory_live.html', false);
          const motion = await evaluate(`(() => {
            const before = ${filterCenters};
            const gib = 1024 ** 3;
            const d = latest, ram = d.ram;
            const change = 16;
            renderReading({...d, cap:d.cap + change, room:d.room + change, read_at:d.read_at + 1,
              ram:{...ram, cap_bytes:ram.cap_bytes + change*gib, room_bytes:ram.room_bytes + change*gib}});
            const tableAnimations = document.querySelector('#walk .walk-table').getAnimations();
            if (!tableAnimations.length) throw new Error('The table must move when the cap changes.');
            const animations = [...tableAnimations, ...document.querySelector('#machine-filter').getAnimations()];
            for (const animation of animations) {
              animation.pause();
              animation.currentTime = 0;
            }
            const first = ${filterCenters};
            for (const animation of animations) animation.finish();
            return {before, first, end:${filterCenters}};
          })()`);
          assert.ok(Math.abs(motion.first.machine - motion.end.machine) > 1, JSON.stringify(motion));
          checkCenters(motion.first, 'First cap animation frame');
          checkCenters(motion.end, 'End of cap animation');

          unnamedPlace = -1;
          const moveWaiters = ['mac', 'natedev', 'mac-linux', 'natedev'].map((machine, index) => ({
            ...wait, name:machine, key:`move-${index}`, place:index + 1, targets:[machine],
            move:{row_id:`move-${index}`},
          }));
          queueFixture = {...reading, held_places:[], move_revision:'fixture-machine-filter',
            waiters:moveWaiters.slice(0, 3)};
          servedReading = queueFixture;
          try {
            await navigate('memory_live.html', false);
            await waitForMoveHandle(evaluate, 'move-0');
            const visitedFilters = [];
            let firstGrip = null;
            for (let tab = 0; tab < 100 && firstGrip === null; tab++) {
              const key = {key:'Tab', code:'Tab', windowsVirtualKeyCode:9};
              await call('Input.dispatchKeyEvent', {type:'rawKeyDown', ...key});
              await call('Input.dispatchKeyEvent', {type:'keyUp', ...key});
              const focused = await evaluate(`(() => {
                const element = document.activeElement;
                return {filter:element.dataset.machineFilter ?? null,
                  grip:element.matches('.queue-grip') ? element.dataset.moveId : null};
              })()`);
              if (focused.filter) visitedFilters.push(focused.filter);
              firstGrip = focused.grip;
            }
            assert.equal(firstGrip, 'move-0');
            assert.deepEqual(visitedFilters, ['natedev', 'mac', 'cloud']);
            await evaluate(`window.pressMoveKey = (id, key) => {
              const grip = document.querySelector('.queue-grip[data-move-id="' + id + '"]');
              grip.focus({preventScroll:true});
              grip.dispatchEvent(new KeyboardEvent('keydown', {key, bubbles:true, cancelable:true}));
            }; true`);
            await evaluate("pressMoveKey('move-0', ' ')");
            assert.equal(await evaluate("document.querySelector('.queue-grip[aria-pressed=true]').dataset.moveId"), 'move-0');
            const macButton = "document.querySelector('[data-machine-filter=mac]')";
            await evaluate(`${macButton}.focus({preventScroll:true}); ${macButton}.click()`);
            assert.equal(await evaluate("document.querySelector('.queue-grip[aria-pressed=true]') === null"), true);
            assert.equal(await evaluate(`${macButton}.getAttribute('aria-pressed')`), 'true');

            const postsBeforeReversal = queuePostCount;
            const displayedOrder = 'displayedQueue.move_line.members.map(row => row.row_id)';
            await evaluate("pressMoveKey('move-0', ' '); pressMoveKey('move-0', 'ArrowDown')");
            assert.deepEqual(await evaluate(displayedOrder), ['move-1', 'move-2', 'move-0']);
            await evaluate("pressMoveKey('move-0', 'ArrowUp')");
            const orderAfterReversal = await evaluate(displayedOrder);
            await evaluate("pressMoveKey('move-0', 'Enter'); queueSends");
            assert.equal(queuePostCount, postsBeforeReversal, 'A reversed keyboard move must send no request.');
            assert.deepEqual(orderAfterReversal, ['move-0', 'move-1', 'move-2']);

            const readAt = queueFixture.read_at + 1;
            queueFixture = {...queueFixture, waiters:moveWaiters};
            servedReading = {...queueFixture, read_at:readAt, walk:[...running, {...running[1], key:'refreshed-mac'}]};
            await evaluate('pageRefresh.refresh(true)');
            assert.equal(await evaluate("Boolean(document.querySelector('tr[data-tip=\"row:refreshed-mac\"]'))"), true);
            const counts = await evaluate(`[
              document.querySelector('.queue-title').lastElementChild.textContent.trim(),
              String(tooltipRows('queuehead', latest)[0].value)
            ]`);
            assert.deepEqual(counts, ['(2)', '2']);

            const posts = queuePostCount;
            await evaluate("pressMoveKey('move-0', ' ')");
            servedReading = {...servedReading, read_at:readAt + 1,
              waiters:[...queueFixture.waiters, {...queueFixture.waiters[0], key:'new-waiter',
                move:{row_id:'new-waiter'}}]};
            await evaluate('pageRefresh.refresh(true)');
            const duringMove = await evaluate(`(() => {
              const tip = document.createElement('div');
              tip.innerHTML = currentBuildsTooltip('queuehead');
              return {
                fetched:latest.waiters.some(row => row.key === 'new-waiter'),
                shown:!!document.querySelector('tr[data-tip="wait:new-waiter"]'),
                lifted:document.querySelector('.queue-grip[aria-pressed=true]')?.dataset.moveId,
                title:document.querySelector('.queue-title').lastElementChild.textContent.trim(),
                hover:tip.querySelector('dd').textContent,
              };
            })()`);
            assert.deepEqual(duringMove, {fetched:true, shown:false, lifted:'move-0', title:'(2)', hover:'2'});
            servedReading = {...queueFixture, read_at:readAt + 2};
            await evaluate('pageRefresh.refresh(true)');
            await evaluate("pressMoveKey('move-0', 'ArrowDown')");
            assert.deepEqual(await evaluate('displayedQueue.move_line.members.map(row => row.row_id)'),
              ['move-1', 'move-2', 'move-0', 'move-3']);
            await evaluate("pressMoveKey('move-0', 'Enter'); queueSends");
            assert.equal(queuePostCount, posts + 1);
            assert.deepEqual(queuePost.destination, {kind:'QueueDrop', neighbor:'move-2', side:'after'});
          } finally {
            queueFixture = null;
          }
          if (machineFilterProof) {
            console.log(JSON.stringify({pass:true, proof:'Machine filter', widths:[1440, 800, 640, 600]}));
            break browserProof;
          }
          await call('Emulation.setDeviceMetricsOverride', {width:desktopWidth,height:1200,deviceScaleFactor:1,mobile:false});
        }
        if (standingProof || !focusedProof) {
          const real = JSON.parse(await readFile(join(repo, 'scripts/build_queue/builds_page_real_rows.json'), 'utf8'));
          servedReading = {...structuredClone(readings.good), staff_names:real.staff_names, walk:real.walk, waiters:real.waiters,
            move_revision:real.move_revision};
          servedReading.ram = {...servedReading.ram, build_tools_bytes:real.build_tools_bytes};
          // The queue-move stub gives the page a token, so the reorder handles draw.
          queueFixture = servedReading;
          if (standingProof && beforePage) await checkStandingOrders(navigate, evaluate, call, 'before.html', folder);
          await checkStandingOrders(navigate, evaluate, call, 'memory_live.html', standingProof && !beforePage ? folder : '');
          queueFixture = null;
          if (standingProof) {
            console.log(JSON.stringify({pass:true, pages:beforePage ? ['baseline', 'current'] : ['current'], widths:[1440, 900]}));
            break browserProof;
          }
          await call('Emulation.setDeviceMetricsOverride', {width:gateMode ? 1400 : 1600,height:1200,deviceScaleFactor:1,mobile:false});
        }
        if (queueConflictProof) {
          await checkLongQueueDrag(navigate, evaluate, call);
          console.log(JSON.stringify({pass:true,proof:'Queue conflict'}));
          break browserProof;
        }
        if (queueDragProof) {
          await call('Emulation.setDeviceMetricsOverride', {width:1440,height:800,deviceScaleFactor:1,mobile:false});
          if (beforePage) await checkQueueDrag(navigate, evaluate, call, true);
        }
        await checkQueueDrag(navigate, evaluate, call);
        await checkLongQueueDrag(navigate, evaluate, call);
        if (queueDragProof) {
          console.log(JSON.stringify({shot:join(folder, 'drag-dark.png')}));
          break browserProof;
        }
        await checkHeadcounts(navigate, evaluate, call);
        if (headcountComparison) console.log(JSON.stringify({pass:true,comparison:'headcount'}));
        else {
          servedReading = base;
          if (!focusedProof) await checkRunningTip(navigate, evaluate, call, desktopWidth);
          await checkPage(navigate, evaluate, call);
        }
      } finally {
        // A tab left open would keep its page timers running in the shared Chrome.
        // Chrome can hold back its answer to the close, so the proof sends the close and does not wait for it.
        if (targetId && ws.readyState === WebSocket.OPEN) ws.send(JSON.stringify({id:-1,method:'Target.closeTarget',params:{targetId}}));
        // This close also ends the requests that still wait. Their errors must not hide the fault that stopped the proof.
        process.on('unhandledRejection', error => { if (!debuggerError || error !== debuggerError) throw error; });
        ws?.close();
      }

      async function checkSwapFocus(navigate, evaluate) {
        await navigate('memory_live.html', false);
        const focus = await evaluate(`(() => {
          document.querySelector('#pill').click();
          const dialog = document.querySelector('#builds-swap-dialog');
          const selector = '.pool-toggle[data-owner-key="pool:outside"]';
          const button = dialog.querySelector(selector);
          button.focus();
          const before = dialog.matches(':modal') && document.activeElement === button;
          render({...latest, read_at:latest.read_at + 1});
          return {before, replaced:!button.isConnected, restored:document.activeElement === dialog.querySelector(selector)};
        })()`);
        assert.deepEqual(focus, {before:true, replaced:true, restored:true});
      }

      async function checkParentSpace(navigate, evaluate) {
        await navigate('memory_live.html');
        const states = await evaluate(`(async () => {
          const checked = [];
          for (const tag of ['select', 'button']) {
            const control = document.createElement(tag);
            document.body.append(control);
            await new Promise(resolve => {
              window.addEventListener('message', () => {
                checked.push({focused:document.hasFocus() && document.activeElement === control, paused});
                resolve();
              }, {once:true});
              parent.postMessage('console-space', location.origin);
              control.focus();
            });
            control.remove();
            if (paused) setPaused(false);
          }
          return checked;
        })()`);
        assert.deepEqual(states, [{focused:true, paused:false}, {focused:true, paused:false}]);
      }

      async function checkNewItem(navigate, evaluate, call) {
        const openDraft = async () => {
          await navigate('memory_live.html', false);
          assert.equal(await evaluate(`(() => {
            document.querySelector('.row-add').click();
            const dialog = document.querySelector('#review-new-item');
            window.draft = dialog.querySelector('textarea');
            draft.focus();
            return dialog.matches(':modal') && document.activeElement === draft;
          })()`), true, 'The New item textarea must have focus before the update.');
          await call('Input.insertText', {text:'Hello world'});
          await evaluate('draft.setSelectionRange(5, 5)');
        };
        const draftState = `({
          focus:document.activeElement === draft ? 'textarea' : document.activeElement.id,
          caret:draft.selectionStart, end:draft.selectionEnd,
          text:draft.value
        })`;
        const expected = {focus:'textarea',caret:5,end:5,text:'Hello world'};
        await openDraft();
        assert.deepEqual(await evaluate(draftState), expected);
        await evaluate('render({...latest, read_at:latest.read_at+1})');
        const queue = await evaluate(draftState);
        await evaluate("draft.focus(); renderReport({kind:'IndexUnavailable', reason:'Proof report update'})");
        const report = await evaluate(draftState);
        await call('Input.dispatchKeyEvent', {type:'keyDown', code:'Space', key:' ', text:' ', windowsVirtualKeyCode:32});
        await call('Input.dispatchKeyEvent', {type:'keyUp', code:'Space', key:' ', windowsVirtualKeyCode:32});
        const space = await evaluate(`({...${draftState}, paused})`);
        assert.deepEqual({queue,report,space}, {
          queue:expected, report:expected,
          space:{focus:'textarea',caret:6,end:6,text:'Hello  world',paused:false},
        });
      }

      async function checkQueueDrag(navigate, evaluate, call, before = false) {
        const template = readings.spacing.waiters.find(row => row.kind !== 'cloud');
        const units = ['natemerge', 'unit-board', 'aws', 'postmaster', 'typesafe'];
        unnamedPlace = -1;
        queueFixture = {...structuredClone(readings.spacing), move_revision:'fixture',
          waiters:units.map((unit, index) => ({...template, key:unit, unit, detail:unit,
            name:queueDragProof ? 'test affected' : `${unit} test affected`, title:{unit, step:'test affected'},
            showrunner:['sdlc','sdlc','builds','natedev','natedev'][index],
            since:fixtureTime - (14 - index * 3) * 60, pid:500 + index,
            need:1.2 + index / 10, machine:'natedev', place:index + 1,
            move:{row_id:unit}}))};
        if (!queueDragProof) {
          const cloud = readings.cloud.waiters.find(row => row.kind === 'cloud');
          queueFixture.waiters.push({...cloud, kind:'cloud', name:'cloud fixture', pid:600});
        }
        servedReading = queueFixture;
        await navigate(before ? 'before.html' : 'memory_live.html');
        await evaluate('window.render = window.renderReading; true');
        await waitForMoveHandle(evaluate, 'typesafe');
        const snapshot = () => evaluate(`({
          handles:[...document.querySelectorAll('.queue-grip')].map(button => button.dataset.moveId),
          lifted:document.querySelector('tr.queue-lift .queue-grip')?.dataset.moveId,
          places:[...document.querySelectorAll('tr.wait td.place')].map(cell => cell.textContent),
          line:document.querySelector('#queue-status').textContent,
          action:document.querySelector('#queue-feedback button')?.textContent ?? '',
          messages:[...document.querySelectorAll('[data-send-undo] span')].map(node => node.textContent)
        })`);
        await evaluate("document.querySelector('#walk .queue-title').scrollIntoView({block:'center'}); true");
        const point = selector => evaluate(`(() => {
          const box = document.querySelector(${JSON.stringify(selector)}).getBoundingClientRect();
          return {x:box.left+box.width/2, y:box.top+box.height/2};
        })()`);
        const grip = unit => point(`.queue-grip[data-move-id="${unit}"]`);
        const cell = (unit, name) => point(`tr[data-tip="wait:${unit}"] .${name}`);
        const start = await grip('typesafe');
        const target = await cell('unit-board', 'place');
        await call('Input.dispatchMouseEvent',{type:'mousePressed', ...start, button:'left', buttons:1, clickCount:1});
        await call('Input.dispatchMouseEvent',{type:'mouseMoved', ...target, button:'left', buttons:1});
        const preview = await snapshot();
        assert.deepEqual(preview.handles,['natemerge','typesafe','unit-board','aws','postmaster']);
        assert.equal(preview.lifted,'typesafe');
        assert.ok(await evaluate(`(() => {
          const bounds = selector => document.querySelector(selector).getBoundingClientRect();
          const emphasis = bounds('.queue-emphasis.lift');
          const chart = bounds('.wrow.queue-lift');
          const table = bounds('tr.queue-lift');
          return emphasis.left === chart.left && emphasis.right >= table.right &&
            emphasis.top === chart.top && Math.abs(emphasis.top - table.top) < 1;
        })()`));
        assert.deepEqual(preview.places, queueDragProof ? ['1','2','3','4','5'] : ['1','2','3','4','5','cloud']);
        // A newer reading during the drag keeps the drag. The fixture clock moves to it, so the move answer
        // is newer than every reading the page holds, as on the live service.
        const dragReadAt = await evaluate('latest.read_at + 1');
        queueFixture.read_at = Math.max(queueFixture.read_at, dragReadAt);
        await evaluate(`renderReading({...latest, read_at:${dragReadAt}}); true`);
        assert.deepEqual(await snapshot(),preview);
        await call('Input.dispatchMouseEvent',{type:'mouseReleased', ...target, button:'left', buttons:0, clickCount:1});
        const sent = () => evaluate('queueSends.then(() => true)');
        const message = async text => assert.equal((await snapshot()).messages.at(-1), text);
        const undo = async (id, place) => {
          const restored = await evaluate(`(() => {
            const button = [...document.querySelectorAll('[data-send-undo] button')].at(-1);
            button.click();
            return queuePlace(displayedQueue, ${JSON.stringify(id)});
          })()`);
          assert.equal(restored, place);
          await sent();
        };
        await sent();
        if (queueDragProof) {
          const clip = await evaluate(`(async () => {
            const bounds = selector => document.querySelector(selector).getBoundingClientRect();
            const title = '#walk .queue-title';
            const bottom = [...document.querySelectorAll('#walk tr.wait')].at(-1).getBoundingClientRect().bottom;
            scrollBy(0, bottom - innerHeight + 105);
            await new Promise(requestAnimationFrame);
            const y = Math.floor(bounds(title).top) - 8;
            return {x:0, y:y + scrollY, width:innerWidth, height:innerHeight-y, scale:1};
          })()`);
          const shot = await call('Page.captureScreenshot',{format:'png',captureBeyondViewport:true,clip});
          await writeFile(join(folder, before ? 'before.png' : 'drag-dark.png'), Buffer.from(shot.data,'base64'));
          if (before) return;
        }
        await message('typesafe · test affected moved from 5 to 2');
        assert.equal(await evaluate("document.querySelector('[data-send-undo] button').textContent"), 'Undo');
        assert.equal((await snapshot()).action, '');
        await undo('typesafe', 5);
        assert.deepEqual((await snapshot()).handles, units);
        await evaluate(`(() => {
          window.queueKeys = (id, ...keys) => {
            for (const key of keys) document.querySelector('.queue-grip[data-move-id="' + id + '"]')
              .dispatchEvent(new KeyboardEvent('keydown', {key, bubbles:true}));
          };
          window.liftQueueRow = async (id, seconds) => {
            queueKeys(id, ' ');
            const start = performance.now();
            while (queueAccess.undo_seconds !== seconds) {
              if (performance.now() - start > 3000) throw new Error('The lift did not refresh the Undo time.');
              await new Promise(requestAnimationFrame);
            }
          };
        })()`);
        const keyMove = async (id, direction, seconds, undoNow = false) => {
          queueUndoSeconds = seconds;
          await evaluate(`(async () => {
            const id = ${JSON.stringify(id)};
            await liftQueueRow(id, ${seconds});
            queueKeys(id, ...${JSON.stringify([direction].flat())}, 'Enter');
            if (${undoNow}) document.querySelector('[data-send-undo] button').click();
            await queueSends;
          })()`);
        };
        const duration = () => evaluate(
          "document.querySelector('[data-send-undo]').getAnimations()[0].effect.getTiming().duration");

        // The first lift returns zero while the second read has no reply.
        queueUndoSeconds = 0;
        const secondRead = Promise.withResolvers();
        accessDelays.push(null, secondRead.promise);
        try {
          await evaluate(`queueKeys('aws', ' ', 'Escape'); liftQueueRow('typesafe', 0)`);
          await evaluate("queueKeys('typesafe', 'ArrowUp', 'Enter'); queueSends");
          assert.deepEqual((await snapshot()).messages, []);
          assert.equal((await snapshot()).handles[3], 'typesafe');
        } finally {
          secondRead.resolve();
        }
        await keyMove('typesafe', 'ArrowDown', 0);
        queueUndoSeconds = 5;
        await evaluate('refreshQueueAccess()');

        // Send both moves before Chrome can process the first refusal.
        queueRefusal = {row:'aws', status:409, reason:'The queue refused the move.'};
        await evaluate(`queueKeys('aws', ' ', 'ArrowUp', 'Enter');
          queueKeys('unit-board', ' ', 'ArrowUp', 'ArrowUp', 'Enter'); queueSends`);
        queueRefusal = null;
        assert.deepEqual((await snapshot()).handles, ['unit-board', 'natemerge', 'aws', 'postmaster', 'typesafe']);
        await undo('unit-board', 2);
        assert.deepEqual((await snapshot()).handles, units);

        // The page repeats an accepted move with a lost reply, and gets its saved reply.
        loseMoveReply = true;
        const lostPosts = queuePostCount;
        await keyMove('aws', ['ArrowUp', 'ArrowUp'], 5);
        assert.deepEqual([queuePostCount, queuePost.request_id], [lostPosts + 2, lostMoveId]);
        const found = await snapshot();
        assert.deepEqual([found.handles[0], found.line, found.action], ['aws', '', '']);
        await message('aws · test affected moved from 3 to 1');
        await undo('aws', 3);
        assert.deepEqual((await snapshot()).handles, units);

        // Click Undo while the keyboard holds another row.
        await keyMove('typesafe', 'ArrowUp', 5);
        await evaluate("queueKeys('aws', ' ', 'ArrowUp')");
        assert.equal((await snapshot()).lifted, 'aws');
        const undoPoint = await point('[data-send-undo] button');
        await call('Input.dispatchMouseEvent',{type:'mousePressed', ...undoPoint, button:'left', buttons:1, clickCount:1});
        await call('Input.dispatchMouseEvent',{type:'mouseReleased', ...undoPoint, button:'left', buttons:0, clickCount:1});
        await sent();
        assert.equal((await snapshot()).lifted, undefined);
        assert.deepEqual((await snapshot()).handles, units);

        await keyMove('unit-board', 'ArrowUp', 5);
        const firstMove = queuePost.request_id;
        assert.equal(await duration(), 5000);
        await keyMove('typesafe', 'ArrowUp', 5);
        const secondMove = queuePost.request_id;
        assert.deepEqual((await snapshot()).messages, [
          'unit-board · test affected moved from 2 to 1', 'typesafe · test affected moved from 5 to 4']);
        await undo('typesafe', 5);
        assert.equal(queuePost.move_request_id, secondMove);
        await undo('unit-board', 2);
        assert.equal(queuePost.move_request_id, firstMove);
        assert.deepEqual((await snapshot()).handles, units);

        queueRefusal = {status:409, reason:'That step left the queue.'};
        const posts = queuePostCount;
        await keyMove('typesafe', 'ArrowUp', 5, true);
        assert.equal(queuePostCount, posts + 1, 'A refused move must cancel its pending Undo.');
        assert.deepEqual((await snapshot()).handles, units);
        assert.equal((await snapshot()).line, queueRefusal.reason);
        assert.deepEqual((await snapshot()).messages, []);
        // The stub holds the repeated request open, so the line does not change while the proof reads it.
        const repeated = Promise.withResolvers();
        const busyRefusal = {status:503, reason:'The queue is busy.', once:true, hold:repeated.promise};
        queueRefusal = busyRefusal;
        // The page sends the move again until the queue answers. Its Undo waits behind it.
        const busyMove = keyMove('typesafe', 'ArrowUp', 5, true);
        while (queuePostCount < posts + 3) await new Promise(resolve => setTimeout(resolve, 20));
        const busy = await snapshot();
        assert.deepEqual([busy.handles, busy.line, busy.action], [units, 'The queue could not confirm the move.', '']);
        assert.equal(queuePost.request_id, busyRefusal.requestId);
        moveHold = null;
        repeated.resolve();
        await busyMove;
        assert.equal((await snapshot()).line, '');
        assert.equal(queuePostCount, posts + 4, 'The refused move repeats one time, and its Undo follows.');
        assert.deepEqual([queuePost.kind, queuePost.move_request_id], ['QueueUndoRequest', busyRefusal.requestId]);
        assert.equal(confirmedQueueLine.members.at(-1).row_id, 'typesafe');
        assert.deepEqual((await snapshot()).handles, units);
        await keyMove('typesafe', 'ArrowUp', 5);
        await message('typesafe · test affected moved from 5 to 4');
        queueRefusal = {status:409, reason:'The old neighbor left the queue.'};
        await undo('typesafe', 5);
        assert.equal((await snapshot()).line, 'Undo not available');
        assert.equal((await snapshot()).handles[3], 'typesafe');
        queueRefusal = null;
        await keyMove('typesafe', 'ArrowDown', 0);
        assert.deepEqual((await snapshot()).messages, []);
        assert.deepEqual((await snapshot()).handles, units);

        await keyMove('typesafe', 'ArrowUp', 1);
        await message('typesafe · test affected moved from 5 to 4');
        assert.equal(await duration(), 1000);
        await evaluate("document.querySelector('[data-send-undo]').getAnimations()[0].finished.then(() => true)");
        assert.deepEqual((await snapshot()).messages, []);
        assert.equal((await snapshot()).action, '');
        assert.equal((await snapshot()).handles[3], 'typesafe');
        await keyMove('typesafe', 'ArrowDown', 5, true);
        assert.equal(queuePost.kind, 'QueueUndoRequest');
        assert.equal((await snapshot()).handles[3], 'typesafe');
        await keyMove('typesafe', 'ArrowDown', 0);
        queueUndoSeconds = 5;
        await evaluate('refreshQueueAccess()');
        unnamedPlace = 0;
        queueFixture.move_revision += 'head';
        await evaluate('pageRefresh.refresh(true)');
        await evaluate(`(() => {
          const button = document.querySelector('[data-move-id="unit-board"]');
          button.focus();
          button.dispatchEvent(new KeyboardEvent('keydown', {key:' ', bubbles:true}));
          document.activeElement.dispatchEvent(new KeyboardEvent('keydown', {key:'ArrowUp', bubbles:true}));
          return true;
        })()`);
        assert.equal((await snapshot()).line, 'Place 1');
        await evaluate(`document.activeElement.dispatchEvent(new KeyboardEvent('keydown', {key:'Enter', bubbles:true}))`);
        await message('unit-board · test affected moved from 3 to 1');
        assert.equal(await evaluate('document.activeElement.dataset.moveId'), 'unit-board');
        await sent();
        assert.deepEqual(confirmedQueueLine.members.slice(0, 3).map(member => member.row_id),
          ['unit-board', 'unnamed-wait', 'natemerge']);
        assert.deepEqual((await snapshot()).handles, ['unit-board', 'natemerge', 'aws', 'postmaster', 'typesafe']);
        assert.equal(await evaluate(`(() => {
          const button = document.querySelector('[data-send-undo] button');
          button.focus();
          return document.activeElement === button && button.tabIndex >= 0;
        })()`), true);
        await call('Input.dispatchKeyEvent',{type:'keyDown',key:'Enter',code:'Enter',text:'\r',windowsVirtualKeyCode:13});
        await call('Input.dispatchKeyEvent',{type:'keyUp',key:'Enter',code:'Enter',windowsVirtualKeyCode:13});
        assert.equal(await evaluate("queuePlace(displayedQueue, 'unit-board')"), 3);
        await sent();
        unnamedPlace = -1;
        queueFixture.move_revision += 'named';
        await evaluate('pageRefresh.refresh(true)');
        await evaluate(`(() => {
          const button = document.querySelector('[data-move-id="unit-board"]');
          button.focus();
          button.dispatchEvent(new KeyboardEvent('keydown', {key:' ', bubbles:true}));
          document.activeElement.dispatchEvent(new KeyboardEvent('keydown', {key:'ArrowDown', bubbles:true}));
          document.activeElement.dispatchEvent(new KeyboardEvent('keydown', {key:'Enter', bubbles:true}));
          return true;
        })()`);
        await message('unit-board · test affected moved from 2 to 3');
        await sent();
        assert.deepEqual((await snapshot()).handles, ['natemerge', 'aws', 'unit-board', 'postmaster', 'typesafe']);
        const moveStart = await grip('typesafe');
        const moveTarget = await cell('aws', 'machine');
        await call('Input.dispatchMouseEvent',{type:'mousePressed', ...moveStart, button:'left', buttons:1, clickCount:1});
        await call('Input.dispatchMouseEvent',{type:'mouseMoved', ...moveTarget, button:'left', buttons:1});
        queueFixture = structuredClone(queueFixture);
        queueFixture.move_revision += 'joined';
        setQueueWaiters([{...template, key:'remote-start', pid:651,
          name:'remote startup', machine:'mac', targets:['mac'], reason:'remote startup',
          move:{row_id:'remote-start', movable:false}}, ...queueFixture.waiters]);
        await call('Input.dispatchMouseEvent',{type:'mouseReleased', ...moveTarget, button:'left', buttons:0, clickCount:1});
        const changed = ['natemerge', 'typesafe', 'aws', 'unit-board', 'postmaster'];
        await message('typesafe · test affected moved from 5 to 2');
        assert.deepEqual((await snapshot()).handles, changed);
        await sent();
        // A reading written before the answer keeps the move on the page.
        await evaluate('pageRefresh.refresh(true)');
        assert.deepEqual((await snapshot()).handles, changed);
        assert.equal(await evaluate('queueMoves.length'), 1);
        servedReading = queueFixture;
        await evaluate('pageRefresh.refresh(true)');
        assert.deepEqual((await snapshot()).handles, changed);
        assert.equal(await evaluate('queueMoves.length'), 0);
        assert.deepEqual(await evaluate(`['remote-start', 'typesafe'].map(key =>
          document.querySelector('tr[data-tip="wait:' + key + '"] .place').textContent)`), ['1', '3']);
        queueFixture.move_revision += 'new-unit';
        setQueueWaiters(queueFixture.waiters.toSpliced(2, 0, {...template, key:'new-unit', unit:'new-unit', pid:650,
          name:'test affected', since:fixtureTime - 60, title:{unit:'new-unit', step:'test affected'},
          move:{row_id:'new-unit'}}));
        await evaluate('pageRefresh.refresh(true)');
        const retryStart = await grip('typesafe');
        const retryTarget = await cell('new-unit', 'machine');
        await call('Input.dispatchMouseEvent',{type:'mousePressed', ...retryStart, button:'left', buttons:1, clickCount:1});
        await call('Input.dispatchMouseEvent',{type:'mouseMoved', ...retryTarget, button:'left', buttons:1});
        await call('Input.dispatchMouseEvent',{type:'mouseReleased', ...retryTarget, button:'left', buttons:0, clickCount:1});
        await message('typesafe · test affected moved from 4 to 3');
        await sent();
        assert.deepEqual((await snapshot()).handles, ['natemerge', 'typesafe', 'new-unit', 'aws', 'unit-board', 'postmaster']);
        assert.deepEqual(await evaluate(`['remote-start', 'typesafe'].map(key =>
          document.querySelector('tr[data-tip="wait:' + key + '"] .place').textContent)`), ['1', '3']);
        const nextStart = await grip('typesafe');
        const nextTarget = await cell('aws', 'machine');
        await call('Input.dispatchMouseEvent',{type:'mousePressed', ...nextStart, button:'left', buttons:1, clickCount:1});
        await call('Input.dispatchMouseEvent',{type:'mouseMoved', ...nextTarget, button:'left', buttons:1});
        queueFixture = {...queueFixture, move_revision:queueFixture.move_revision + 'left'};
        setQueueWaiters(queueFixture.waiters.filter(row => row.key !== 'remote-start'));
        servedReading = queueFixture;
        await evaluate('pageRefresh.refresh(true)');
        assert.ok(await evaluate('!latest.waiters.some(row => row.key === "remote-start")'));
        assert.ok(await evaluate(`Boolean(document.querySelector('tr[data-tip="wait:remote-start"]'))`));
        await call('Input.dispatchMouseEvent',{type:'mouseReleased', ...nextTarget, button:'left', buttons:0, clickCount:1});
        await message('typesafe · test affected moved from 3 to 4');
        await sent();
        assert.deepEqual((await snapshot()).handles, ['natemerge', 'new-unit', 'aws', 'typesafe', 'unit-board', 'postmaster']);
        assert.ok(await evaluate('!document.querySelector(\'tr[data-tip="wait:remote-start"]\')'));

        queueFixture.move_revision += 'mac-only';
        // The waiting row uses its eligible targets to select the dim icons.
        setQueueWaiters(queueFixture.waiters.toSpliced(2, 0, {...template, key:'mac-only', pid:652,
          name:'Speculative Mac copy', since:fixtureTime - 75, machine:'mac', targets:['mac'], reason:'waiting for mac', why:'target',
          order_note:'Newest eligible copy starts first',
          move:{row_id:'mac-only', movable:false}}));
        await evaluate('pageRefresh.refresh(true)');
        const macStart = await grip('typesafe');
        const macTarget = await cell('natemerge', 'machine');
        await call('Input.dispatchMouseEvent',{type:'mousePressed', ...macStart, button:'left', buttons:1, clickCount:1});
        await call('Input.dispatchMouseEvent',{type:'mouseMoved', ...macTarget, button:'left', buttons:1});
        await call('Input.dispatchMouseEvent',{type:'mouseReleased', ...macTarget, button:'left', buttons:0, clickCount:1});
        await message('typesafe · test affected moved from 5 to 1');
        assert.deepEqual(await evaluate(`['typesafe', 'natemerge', 'new-unit', 'mac-only'].map(key =>
          document.querySelector('tr[data-tip="wait:' + key + '"] .place').textContent)`), ['1', '2', '3', '4']);
        assert.deepEqual(await evaluate(`[...document.querySelectorAll('tr[data-tip="wait:mac-only"] td.machine .machine')]
          .map(icon => [icon.dataset.machine, icon.classList.contains('dim')])`), [['mac', true]]);
        assert.ok(!(await snapshot()).handles.includes('mac-only'));
        assert.ok(await evaluate(`document.querySelector('.wrow[data-tip="wait:mac-only"]').textContent.includes('Newest eligible copy starts first')`));
        assert.equal(await evaluate(`document.querySelector('.wrow[data-tip="wait:mac-only"] .amounts').textContent`), '');

        // The move answer changes the unnamed row's position in the stub.
        await sent();
        unnamedPlace = 1;
        queueFixture.move_revision += 'head-undo';
        await evaluate('pageRefresh.refresh(true)');
        await evaluate(`(() => {
          const button = document.querySelector('[data-move-id="typesafe"]');
          button.focus();
          button.dispatchEvent(new KeyboardEvent('keydown', {key:' ', bubbles:true}));
          document.activeElement.dispatchEvent(new KeyboardEvent('keydown', {key:'ArrowDown', bubbles:true}));
          document.activeElement.dispatchEvent(new KeyboardEvent('keydown', {key:'Enter', bubbles:true}));
          return true;
        })()`);
        await message('typesafe · test affected moved from 1 to 3');
        await sent();
        assert.deepEqual(confirmedQueueLine.members.slice(0, 3).map(member => member.row_id),
          ['unnamed-wait', 'natemerge', 'typesafe']);
        await undo('typesafe', 1);
        assert.deepEqual(confirmedQueueLine.members.slice(0, 3).map(member => member.row_id),
          ['typesafe', 'unnamed-wait', 'natemerge']);
        assert.deepEqual((await snapshot()).handles.slice(0, 2), ['typesafe', 'natemerge']);

        queueFixture = null;
        servedReading = base;
      }

      async function checkLongQueueDrag(navigate, evaluate, call) {
        const restoreSize = await evaluate('({width:innerWidth, height:innerHeight})');
        const resize = size => call('Emulation.setDeviceMetricsOverride', {...size, deviceScaleFactor:1, mobile:false});
        await resize({width:1440, height:800});
        const template = readings.spacing.waiters.find(row => row.kind !== 'cloud');
        const moving = 'drag-25';
        const head = {kind:'QueueHeadDrop'};
        const point = selector => evaluate(`(() => {
          const row = document.querySelector(${JSON.stringify(selector)});
          if (!row) return null;
          const box = row.getBoundingClientRect();
          return {x:box.left + box.width/2, y:box.top + box.height/2};
        })()`);
        const grip = id => point(`.queue-grip[data-move-id="${id}"]`);
        const mouse = (type, position) => call('Input.dispatchMouseEvent', {
          type, ...position, button:'left', buttons:type === 'mouseReleased' ? 0 : 1, clickCount:1,
        });
        const start = async (held, align = 'center', id = moving, place = '26') => {
          unnamedPlace = -1;
          queuePost = null;
          queuePostCount = 0;
          queueFixture = {...structuredClone(readings.spacing), move_revision:'fixture-long',
            held_places:[{kind:'held', key:'drag-held', unit:'held',
              position:held, verify:'', step:'', kept_until:'12:00 UTC', targets:['natedev']}],
            waiters:Array.from({length:queueConflictProof ? 25 : 27}, (_, index) => {
              const unit = `drag-${index + 1}`;
              const machine = queueConflictProof && index === 9 ? 'mac' : 'natedev';
              return {...template, key:unit, unit, detail:unit, name:'test affected', title:{unit, step:'test affected'},
                machine, move:{row_id:unit, movable:machine === 'natedev', kept_before:Number(index + 1 >= held)}};
            })};
          servedReading = queueFixture;
          await navigate('memory_live.html');
          await waitForMoveHandle(evaluate, id);
          assert.equal(await movingPlace(id), place);
          await evaluate(`document.querySelector('.queue-grip[data-move-id="${id}"]')
            .scrollIntoView({block:'${align}'}); true`);
          await mouse('mousePressed', await grip(id));
        };
        const showQueueTop = () =>
          evaluate("document.querySelector('#walk .queue-title').scrollIntoView({block:'start'}); true");
        const placeCell = (id = moving) => `tr[data-tip="wait:${id}"] .place`;
        const movingPlace = id => evaluate(`document.querySelector(${JSON.stringify(placeCell(id))}).textContent`);
        const release = async position => {
          await mouse('mouseReleased', position);
          const message = await evaluate(`queueSends.then(() => document.querySelector('#queue-status').textContent)`);
          return {destination:queuePost?.destination ?? null, message};
        };

        if (queueConflictProof) {
          const id = 'drag-11';
          await start(5, 'center', id, '12');
          const target = await point(placeCell('drag-7'));
          await mouse('mouseMoved', target);
          assert.equal(await movingPlace(id), '8');
          // The moved row leaves the queue during the drag; only that refuses a move (List 944).
          await evaluate('window.render = window.renderReading; true');
          queueFixture.move_revision += 'left';
          queueFixture.read_at += 1;
          setQueueWaiters(queueFixture.waiters.filter(row => row.key !== id));
          assert.deepEqual(await release(target), {
            destination:{kind:'QueueDrop', neighbor:'drag-7', side:'before'},
            message:'That step left the queue.',
          });
          assert.equal(await evaluate("document.querySelectorAll('[data-send-undo]').length"), 0);
          assert.ok(await evaluate(`(() => {
            const {top, bottom, height} = document.querySelector('#queue-feedback').getBoundingClientRect();
            return height > 0 && top >= 0 && bottom <= innerHeight;
          })()`), 'The refusal reason must be visible at the drop position.');
          assert.ok(await evaluate(`new Promise(resolve => {
            const started = performance.now();
            const check = () => {
              if (!document.querySelector(${JSON.stringify(placeCell(id))})) resolve(true);
              else if (performance.now() - started > 5000) resolve(false);
              else setTimeout(check, 50);
            };
            check();
          })`), 'The row that left must leave the page after the refusal.');
          return;
        }

        const edgeRow = 'drag-26';
        await start(27, 'end', edgeRow);
        const edge = {x:(await grip(edgeRow)).x, y:2};
        assert.ok(await evaluate(`document.elementFromPoint(${edge.x}, ${edge.y}).closest('.page-top') !== null`));
        const {before, started} = await evaluate(`(() => {
          const before = scrollY;
          const now = performance.now.bind(performance);
          const started = now();
          // Simulate a slow first scroll frame without delaying the browser.
          performance.now = () => now() + (scrollY < before ? 3000 : 0);
          return {before, started};
        })()`);
        await mouse('mouseMoved', edge);
        const edgePreview = await evaluate(`new Promise(resolve => {
          let scrollTop = ${before};
          let lastProgress = ${started};
          function check() {
            const now = performance.now();
            if (scrollY < scrollTop) {
              scrollTop = scrollY;
              lastProgress = now;
            }
            const destination = queueDrag.destination;
            if (destination?.kind !== 'QueueHeadDrop' && queueDrag.scrollFrame !== null && now - lastProgress < 3000) {
              requestAnimationFrame(check);
              return;
            }
            delete performance.now;
            resolve({scrolled:scrollY < ${before}, destination,
              overHeader:document.elementFromPoint(${edge.x}, ${edge.y}).closest('.page-top') !== null,
              place:document.querySelector(${JSON.stringify(placeCell(edgeRow))}).textContent});
          }
          requestAnimationFrame(check);
        })`);
        const edgeDrop = {destination:(await release(edge)).destination, posts:queuePostCount};

        await start(1);
        await mouse('mouseMoved', await grip('drag-24'));
        assert.equal(await movingPlace(), '25');
        const back = await grip('drag-24');
        await mouse('mouseMoved', back);
        assert.equal(await movingPlace(), '26');
        const startDrop = await release(back);

        await start(1);
        await showQueueTop();
        await mouse('mouseMoved', await grip('drag-1'));
        // A head drop goes ahead of the kept place (List 835 service order).
        assert.equal(await movingPlace(), '1');
        const heldDrop = await release(await point('tr.held .place'));

        await start(1);
        await showQueueTop();
        await mouse('mouseMoved', await grip('drag-1'));
        await evaluate(`(() => {
          const original = window.setTimeout;
          window.setTimeout = (callback, delay, ...args) => {
            if (delay !== queueAccess.highlight_seconds * 1000) return original(callback, delay, ...args);
            window.setTimeout = original;
            window.expireQueueMessage = () => callback(...args);
          };
          return true;
        })()`);
        const outsideDrop = await release({x:1, y:400});
        const cancelNotice = await evaluate(`(() => {
          const feedback = document.querySelector('#queue-feedback');
          const {top, bottom, height} = feedback.getBoundingClientRect();
          const visible = height > 0 && top >= 0 && bottom <= innerHeight;
          const usesHighlightDelay = Boolean(window.expireQueueMessage);
          window.expireQueueMessage?.();
          return {visible, usesHighlightDelay, hidden:feedback.hidden, text:document.querySelector('#queue-status').textContent};
        })()`);
        const result = {
          edgePreview, edgeDrop, startDrop, heldDrop:heldDrop.destination, outsideDrop, cancelNotice,
        };
        if (queueDragProof) console.log(JSON.stringify(result));
        assert.deepEqual(result, {
          edgePreview:{scrolled:true, destination:head, overHeader:true, place:'1'},
          edgeDrop:{destination:head, posts:1},
          startDrop:{destination:null, message:''}, heldDrop:head,
          outsideDrop:{destination:null, message:'Not moved. Release the row inside the list.'},
          cancelNotice:{visible:true, usesHighlightDelay:true, hidden:true, text:''},
        });
        queueFixture = null;
        servedReading = base;
        await resize(restoreSize);
      }

      async function checkWaitingMachineTip(navigate, evaluate, call) {
        servedReading = readings.machine_waits_before;
        const key = servedReading.waiters.find(row => row.pid === 8100).key;
        const triggerKey = 'machine:wait:' + key;
        const rowFor = key => `document.querySelector('tr[data-tip="wait:' + CSS.escape(${JSON.stringify(key)}) + '"]')`;
        const row = rowFor(key);
        async function hoverMachine(waitKey, machine) {
          await call('Input.dispatchMouseEvent', {type:'mouseMoved', x:2, y:2});
          const waitRow = rowFor(waitKey);
          const point = await evaluate(`(async () => {
            document.querySelector('.legend-box').open = false;
            fitLabels();
            document.body.style.paddingBottom = '100vh';
            scrollBy(0, ${waitRow}.getBoundingClientRect().top - 136);
            await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
            const target = ${waitRow}.querySelector('td.machine [data-machine=' + CSS.escape(${JSON.stringify(machine)}) + ']');
            const box = target.getBoundingClientRect();
            return {x:box.left + box.width/2, y:box.top + box.height/2};
          })()`);
          await call('Input.dispatchMouseEvent', {type:'mouseMoved', ...point});
          return point;
        }
        const tooltip = (waitRow = row) => evaluate(`(() => {
          const tip = document.querySelector('#tip.on');
          const table = tip?.querySelector('.machine-waits table');
          if (!table) return {key:tips.key()};
          const headers = [...table.tHead.rows[0].cells];
          const columns = headers.map(cell => cell.getBoundingClientRect());
          const rows = [...table.tBodies[0].rows];
          return {key:tips.key(), width:innerWidth, dark:matchMedia('(prefers-color-scheme: dark)').matches,
            headings:headers.map(cell => cell.textContent),
            waits:rows.map(row => [row.cells[0].querySelector('[role=img]').getAttribute('aria-label'),
              row.cells[1].textContent, row.cells[2].textContent]),
            icons:[...${waitRow}.querySelectorAll('td.machine [role=img]')].map(icon => icon.getAttribute('aria-label')),
            aligned:rows.every(row => [...row.cells].every((cell, i) => cell.getBoundingClientRect().left === columns[i].left)),
            widest:columns[2].width > Math.max(columns[0].width, columns[1].width),
            oldWait:[...tip.querySelectorAll('dt')].some(label => label.textContent === 'Waits for'),
            because:[...tip.querySelectorAll('dt')].some(label => label.textContent === 'Because'),
            extraReasons:/cloud slots full|the queue did not record a reason|the target does not support this repository/
              .test(tip.textContent)};
        })()`);
        const rowTip = () => evaluate(`(() => {
          const tip = document.createElement('template');
          tip.innerHTML = pageTooltipHtml(${JSON.stringify('wait:' + key)}, displayedQueue);
          const because = [...tip.content.querySelectorAll('dt')].find(label => label.textContent === 'Because');
          const value = because?.nextElementSibling;
          const shown = value?.textContent ? value : value?.nextElementSibling;
          // nate, 12-16 (L2918): a machine shows as its icon; read each icon as [name].
          shown?.querySelectorAll('[role=img]').forEach(icon => icon.replaceWith('[' + icon.getAttribute('aria-label') + ']'));
          return shown?.textContent || '';
        })()`);
        await call('Emulation.setDeviceMetricsOverride', {width:1440,height:1200,deviceScaleFactor:1,mobile:false});
        await navigate('memory_live.html', false);
        const point = await hoverMachine(key, 'mac');
        const before = await tooltip();
        assert.deepEqual(before, {key:triggerKey, width:1440, dark:true, headings:['Runs on', 'Place', 'Waiting for'],
          waits:[['natedev','2nd','memory'], ['mac','4th','the target is busy'], ['mac-linux','1st','—'],
            ['aws','1st','AWS slot']],
          icons:['natedev', 'mac', 'mac-linux', 'aws'],
          aligned:true, widest:true, oldWait:false, because:false, extraReasons:false});
        assert.equal(await rowTip(), '[aws] cloud slots full');
        if (waitingMachineShot) {
          const clip = await evaluate(`(() => {
            const bounds = ${row}.getBoundingClientRect();
            placeTip(${point.x}, bounds.bottom - 4);
            const tip = document.querySelector('#tip.on').getBoundingClientRect();
            const left = Math.floor(Math.min(bounds.left, tip.left)) - 6;
            const top = Math.floor(Math.min(bounds.top, tip.top)) - 6;
            const right = Math.ceil(Math.max(bounds.right, tip.right)) + 6;
            const bottom = Math.ceil(Math.max(bounds.bottom, tip.bottom)) + 6;
            if (tip.top < bounds.bottom || left < 0 || top < 0 || right > innerWidth || bottom > innerHeight)
              throw new Error('The waiting row and tooltip do not fit in the crop.');
            return {x:left + scrollX, y:top + scrollY, width:right - left, height:bottom - top, scale:1};
          })()`);
          const shot = await call('Page.captureScreenshot', {format:'png',captureBeyondViewport:true,clip});
          await mkdir(dirname(resolve(waitingMachineShot)), {recursive:true});
          await writeFile(waitingMachineShot, Buffer.from(shot.data, 'base64'));
        }
        servedReading = readings.machine_waits_after;
        await evaluate('pageRefresh.refresh(true)');
        assert.deepEqual(await tooltip(), {...before,
          waits:[['natedev','1st','its turn'], ['mac','3rd','the target is busy'], ['aws','1st','AWS slot']],
          icons:['natedev', 'mac', 'aws']});
        assert.equal(await rowTip(), '[mac-linux] the target does not support this repository · [aws] cloud slots full');
        servedReading = readings.machine_waits_empty;
        await evaluate('pageRefresh.refresh(true)');
        assert.ok(await evaluate(`Boolean(${row})`));
        assert.equal(await evaluate("document.querySelector('#tip').classList.contains('on')"), false);

        servedReading = readings.machine_waits_after;
        await navigate('memory_live.html', false);
        await hoverMachine(key, 'mac');
        assert.equal((await tooltip()).key, triggerKey);
        servedReading = {...servedReading, waiters:servedReading.waiters.filter(wait => wait.key !== key)};
        await evaluate('pageRefresh.refresh(true)');
        assert.equal(await evaluate("document.querySelector('#tip').classList.contains('on')"), false);

        for (const [reading, waits] of [
          [readings.macroute_held, [[8100, 'mac', [
            ['natedev', '1st', 'memory'],
            ['mac', '1st', "build hold by fixture owner until released — fixture hold"],
          ]]]],
          [readings.macroute_hold_fallback, [[8100, 'mac', [['natedev','1st','memory'], ['mac','1st','blocked by fixture owner until released']]]]],
          [readings.macroute_other_repository, [[8100, 'mac', [['natedev','1st','memory'], ['mac','1st','—']]]]],
          [readings.aws_slot_wait, [[8100, 'aws', [['aws','1st','AWS slot']]], [700001, 'aws', [['aws','—','launch']]],
            [700002, 'aws', [['aws','1st','AWS slot']]], [8101, 'aws', [['aws','2nd','AWS slot']]]]],
        ]) {
          servedReading = reading;
          await navigate('memory_live.html', false);
          for (const [pid, machine, expected] of waits) {
            const waitKey = reading.waiters.find(wait => wait.pid === pid).key;
            await hoverMachine(waitKey, machine);
            const actual = await tooltip(rowFor(waitKey));
            assert.equal(actual.key, 'machine:wait:' + waitKey);
            assert.deepEqual(actual.waits, expected);
          }
        }

        servedReading = readings.machine_move_before;
        const moved = servedReading.waiters.find(wait => wait.pid === 201);
        const movedRow = rowFor(moved.key);
        await navigate('memory_live.html', false);
        await hoverMachine(moved.key, 'natedev');
        const place = () => evaluate(`(() => {
          const cell = document.querySelector('#tip.on .machine-waits tbody tr')?.cells[1];
          return [${movedRow}.querySelector('td.place').textContent, cell?.textContent,
            cell?.classList.contains('queue-highlight')];
        })()`);
        assert.deepEqual(await place(), ['2', '2nd', false]);
        const move = {rowId:moved.move.row_id, drop:{kind:'QueueHeadDrop'}, answeredAt:0};
        await evaluate(`queueMoves.push(${JSON.stringify(move)}); showQueue(latest); true`);
        assert.deepEqual(await place(), ['1', 'Pending', true]);
        await evaluate('queueMoves[0].answeredAt = latest.read_at; true');
        await evaluate('pageRefresh.refresh(true)');
        assert.deepEqual(await place(), ['1', 'Pending', true]);
        servedReading = {...readings.machine_move_confirmed, read_at:servedReading.read_at + 1};
        await evaluate('pageRefresh.refresh(true)');
        assert.deepEqual(await place(), ['1', '1st', false]);
        servedReading = base;
      }

      async function checkRunningTip(navigate, evaluate, call, desktopWidth) {
        // nate, 12-01 (List 1086), producer 22:20: the tooltip is as wide as its longest line plus its padding.
        // The values share one column, so the longest line is the larger of the title with its status
        // and the widest label plus the widest value. The charts and captions are not lines.
        const longestTipLine = `((card, labels) => {
          // A cell is measured at its max-content width with its padding, so a value that wraps at the width limit
          // counts at its full length. A Range with white-space: nowrap is not enough: Chrome still breaks a folder at its <wbr>.
          const size = cell => { const width = cell.style.width; cell.style.width = 'max-content';
            const full = cell.getBoundingClientRect().width; cell.style.width = width; return full; };
          const pad = cell => parseFloat(getComputedStyle(cell).paddingLeft) + parseFloat(getComputedStyle(cell).paddingRight);
          const [title, ...fields] = labels.filter(label => label.nextElementSibling?.tagName === 'DD');
          const titleLine = size(title) + size(title.nextElementSibling);
          const fieldLine = Math.max(...fields.map(size)) + Math.max(...fields.map(label => size(label.nextElementSibling)));
          return Math.max(titleLine, fieldLine) + pad(card);
        })`;
        const source = base.walk.find(row => row.queued && !row.ci);
        assert.ok(source);
        const key = 'row:running-tip';
        const programMemoryPath = 'program_memory/running-tip.json';
        const run = {...source, key:'running-tip', name:'research nextest hana', unit:'research', showrunner:'hana',
          title:{unit:'research',step:'nextest hana'}, caller:'research', runner:'', detail:'',
          about:'Runs the selected tests', machine:'natedev', started_at:fixtureTime-600, used:2.1, reserved:9.6,
          counted:11.7, targets:['natedev'],
          verify:{verb:'test',step:'nextest',total:1,position:1,
            call:'verify test hana --filter screen_population --manifest-path crates/render_pipeline/Cargo.toml'},
          progress:{kind:'RowProgress',phase:'building',done:830,total:843,percent:98.5,unit:'units'},
          run_folder:{kind:'RecordedRunFolder',home:'/home/fixture',
            path:'/home/fixture/worktrees/hana/research/screen-population-rendering-diagnostics'},
          program_memory:programMemoryPath, cpu:{seconds:1412.4}};
        servedReading = {...base, walk:[run], waiters:[], held_places:[]};
        // One chart of each height that the parts of a run can give, a chart that is missing, and last the chart of the run.
        const chart = JSON.parse(await readFile(join(folder, programMemoryPath), 'utf8'));
        const withoutTests = {...chart, test_reserve:null, live:{...chart.live, test:null},
          past:{...chart.past, test:null, hana_crate_bands:[], hana_compile_ms:0}};
        const modules = {...withoutTests, part_name:'Test'};
        const awsRows = {
          'program_memory/aws-gate.json':{machine:'claude-aws', scaler_run:{target:'claude-aws'}, verify:null,
            title:{unit:'demo', step:'test all'}, targets:['claude-aws']},
          'program_memory/aws-gpu.json':{machine:'hana-gpu', assignment_target:'hana-gpu', targets:[]},
        };
        awsRows['program_memory/aws-merge.json'] = {...awsRows['program_memory/aws-gate.json'],
          merge_group:{repository:'demo', changes:2, units:2, merged:0, sent_back:0, pending:2, since:run.started_at}};
        awsRows['program_memory/aws-unavailable.json'] = {...awsRows['program_memory/aws-gpu.json'],
          used:{kind:'RemoteMemoryUnavailable'}, progress:null, read_at:null};
        const macRows = {
          'program_memory/mac-compile.json':{stage:{kind:'MacBuilding'}, progress:run.progress},
          'program_memory/mac-test.json':{stage:{kind:'MacTesting'},
            progress:{kind:'RowProgress', phase:'testing', done:7, total:10, percent:70, unit:'tests'}},
        };
        const macSamples = [[0, 1024 ** 3], [30000, 2 * 1024 ** 3]];
        const macPhase = {state:'sampling', duration_ms:42000, segments:[macSamples], peak:macSamples[1]};
        const macChart = {...chart, compile_reserve:null, test_reserve:null};
        const gpuSamples = [[0, 1024 ** 3], [60000, 2 * 1024 ** 3]];
        const chartCases = {modules, 'no-reserve':{...modules, compile_reserve:null},
          'mac-compile':{...macChart, live:{...chart.live, compile:macPhase}},
          'mac-test':{...macChart, live:{...chart.live, compile:{...chart.live.compile, state:'complete'}, test:macPhase}},
          'aws-gate':{...modules, whole_machine:true, compile_reserve:null, past:null, peak_run:null,
            live:{...modules.live, compile:{...modules.live.compile, segments:[[modules.live.compile.peak]]}}},
          'aws-gpu':{...chart, whole_machine:true, compile_reserve:null, test_reserve:null,
            live:{...chart.live, compile:{...chart.live.compile, state:'complete'},
              test:{state:'sampling', duration_ms:60000, segments:[gpuSamples], peak:gpuSamples[1]}}},
          'no-past':{...chart, past:null, peak_run:null, test_reserve:null}, 'no-tests':withoutTests,
          'two-crate-parts':{...chart, past:{...chart.past, hana_crate_bands:[[1000,4000],[8000,12000]], hana_compile_ms:7000}}};
        chartCases['aws-merge'] = chartCases['aws-gate'];
        chartCases['aws-unavailable'] = chartCases['aws-gpu'];
        for (const [name, value] of Object.entries(chartCases)) chartFiles.set(`/program_memory/${name}.json`, JSON.stringify(value));
        const chartPaths = [...Object.keys(chartCases), 'missing'].map(name => `program_memory/${name}.json`).concat(programMemoryPath);
        async function checkChartArrival(width) {
          assert.equal(chartReads, 0, 'The page must read no chart file while no tooltip is open.');
          for (const path of chartPaths) {
            let release;
            chartHold = new Promise(resolve => { release = resolve; });
            const aws = awsRows[path];
            const mac = macRows[path];
            const remote = mac ? {kind:'mac-build', machine:'mac', targets:['mac'], ...mac} : aws;
            const box = `(() => { const card = document.querySelector('#tip');
              const {left, top, width, height} = card.getBoundingClientRect();
              const memory = [...card.querySelectorAll('dt')].filter(dt => dt.textContent === 'Memory');
              const scope = memory.map(dt => {
                const value = dt.nextElementSibling, next = value.nextElementSibling;
                return [value.textContent, next.matches('.program-keys') ? 'chart' : next.textContent,
                  dt.classList.contains('group'), next.classList.contains('group')];
              });
              const table = card.querySelector('.program-phase-values');
              const keys = card.querySelector('.program-keys');
              const labels = [...card.querySelectorAll('dt')];
              const progress = labels.at(-1).nextElementSibling;
              return {fields:labels.map(dt => dt.textContent).slice(-4),
                belowProgress:keys.getBoundingClientRect().top >= progress.getBoundingClientRect().bottom,
                reserveLines:card.querySelectorAll('polyline.program-reserve').length,
                box:[left, top, width, height].map(size => Math.round(size * 100) / 100), svg:document.querySelector('#tip .program-phase svg').getBoundingClientRect().top,
                scope, reserved:keys.textContent.includes('Reserved') || table.textContent.includes('Reserved'),
                tableGap:table.getBoundingClientRect().bottom - table.rows[table.rows.length - 1].getBoundingClientRect().bottom,
                empty:!!document.querySelector('#tip .program-phase.empty'), words:document.querySelector('#tip .program-phase svg').textContent.trim()}; })()`;
            const before = await evaluate(`(() => { hideTip();
              Object.assign(latest.walk[0], {kind:null, stage:null, scaler_run:null, assignment_target:null, read_at:null, merge_group:null}, proofData.walk[0],
                ${JSON.stringify(remote ? {queued:false, read_at:fixtureTime-3, reserved:0, counted:0, ...remote} : {})}, {program_memory:'${path}'});
              const row = document.querySelector('.wrow[data-tip="${key}"]').getBoundingClientRect();
              showTip('${key}', row.left + 200, row.bottom + 8); return ${box}; })()`);
            const read = chartReads;
            release();
            const after = await evaluate(`(async () => { while (programChart.reading) await new Promise(resolve => setTimeout(resolve, 5));
              return ${box}; })()`);
            const missing = path.includes('missing');
            assert.deepEqual([before.empty, before.words, after.empty], [true, '', missing], `${width} px, ${path}: ` + JSON.stringify({before, after, read}));
            if (missing) assert.equal(after.words, 'Chart not available.');
            const next = ['program_memory/aws-merge.json', 'program_memory/aws-unavailable.json'].includes(path)
              ? 'chart' : 'Reading age';
            for (const state of [before, after]) {
              assert.deepEqual(state.scope, aws ? [['whole machine', next, true, false]] : [], path);
              if (mac) {
                const progress = path === 'program_memory/mac-test.json' ? 'Testing' : 'Building';
                assert.deepEqual(state.fields, ['Reading age', 'In queue cap', 'CPU used', progress], path);
                assert.ok(state.belowProgress, path);
              }
              if (aws || mac) {
                assert.equal(state.reserveLines, 0, path);
                assert.equal(state.reserved, false, path);
                assert.ok(state.tableGap < 2, path);
              }
            }
            if (path === 'program_memory/aws-gate.json') {
              const radius = await evaluate("document.querySelector('#tip .program-phase circle.live')?.r.baseVal.value");
              assert.ok(radius > 0, 'Show the only gate sample as a dot.');
            } else if (path === 'program_memory/aws-gpu.json') {
              const points = await evaluate("document.querySelector('#tip .program-phase polyline.program-live-line:last-of-type')?.points.length");
              assert.equal(points, 2, 'Connect the two GPU test samples with a straight line.');
            }
            if (path === 'program_memory/modules.json' || path === 'program_memory/no-reserve.json') {
              const tip = await evaluate(`(() => {
                const card = document.querySelector('#tip');
                const labels = selector => [...card.querySelectorAll(selector)].map(node => node.textContent);
                return {parts:labels('.program-phase-name'), columns:labels('.program-phase-values th[scope="col"]'),
                  label:card.querySelector('.program-phase svg').getAttribute('aria-label'),
                  words:card.innerText, lines:card.querySelectorAll('polyline.program-reserve').length};
              })()`);
              assert.deepEqual([tip.parts, tip.columns, tip.label], [['Test'], ['Test'], 'Test memory by elapsed time'], path);
              if (path === 'program_memory/no-reserve.json') {
                assert.doesNotMatch(tip.words, /Reserved/);
                assert.equal(tip.lines, 0);
              } else {
                assert.match(tip.words, /Reserved/);
                assert.equal(tip.lines, 1);
              }
            }
            assert.deepEqual([after.box, after.svg], [before.box, before.svg],
              `The tooltip must keep its size and place when the chart arrives (${width} px, ${path}).`);
          }
          chartHold = undefined;
          // The next reading reads the chart file of the open tooltip one time, and reads none when no tooltip is open.
          const reads = [];
          for (const open of [true, false]) {
            chartReads = 0;
            // navigate() stops the drawing of new readings, so this draws one itself.
            await evaluate(`(async () => { ${open ? '' : 'hideTip();'} renderReading(structuredClone(proofData)); await programChart.reading; })()`);
            reads.push(chartReads);
          }
          assert.deepEqual(reads, [1, 0], 'Only an open tooltip reads its chart file with a new reading.');
        }
        try {
          for (const width of [1440, 390]) {
            const capture = runningTipProof && width === 1440;
            await call('Emulation.setDeviceMetricsOverride',{width,height:capture ? 1600 : 1400,deviceScaleFactor:1,mobile:false});
            chartReads = 0;
            await navigate('memory_live.html');
            await checkChartArrival(width);
            const layout = await evaluate(`(() => {
              const bounds = element => element.getBoundingClientRect();
              const row = document.querySelector('tr[data-tip="${key}"]');
              const chartRow = document.querySelector('.wrow[data-tip="${key}"]');
              document.querySelector('.legend-box').open = false;
              fitLabels();
              // Room below the page lets the row scroll to 120 px, so the tooltip opens below it.
              document.body.style.paddingBottom = '100vh';
              scrollBy(0, bounds(row).top - 120);
              const rowBox = bounds(row), chartBox = bounds(chartRow);
              showTip('${key}', chartBox.left + 200, rowBox.bottom + 8);
              const tooltip = document.querySelector('#tip'), tipBox = bounds(tooltip);
              const card = tooltip.firstElementChild;
              const labels = [...card.querySelectorAll(':scope > dt')];
              const titleRange = document.createRange();
              const wrapped = [...labels, card.querySelector(':scope > dd.title')].filter(cell => {
                titleRange.selectNodeContents(cell);
                return titleRange.getBoundingClientRect().height > parseFloat(getComputedStyle(cell).lineHeight);
              }).map(cell => cell.textContent);
              const split = labels.flatMap(label => {
                const walker = document.createTreeWalker(label, NodeFilter.SHOW_TEXT);
                const range = document.createRange();
                for (let node; (node = walker.nextNode());) {
                  for (const word of node.data.matchAll(/\\S+/g)) {
                    range.setStart(node, word.index);
                    range.setEnd(node, word.index + word[0].length);
                    if (range.getClientRects().length > 1) return [word[0]];
                  }
                }
                return [];
              });
              const fitsValue = selector => {
                const cell = card.querySelector(selector);
                return cell.scrollWidth <= cell.clientWidth + 1 && bounds(cell).right <= tipBox.right + 1;
              };
              const left = Math.floor(Math.min(tipBox.left, rowBox.left, chartBox.left));
              const top = Math.floor(Math.min(tipBox.top, rowBox.top, chartBox.top));
              return {width:${width}, tooltip:[tipBox.width,tipBox.height], longest:${longestTipLine}(card, labels),
                // Each line as [label, label width, value width], and each other cell as [class, width], for a failure message.
                lineWidths:labels.map(label => [label.textContent.slice(0, 24), Math.round(bounds(label).width),
                  Math.round(label.nextElementSibling ? bounds(label.nextElementSibling).width : 0)]),
                otherWidths:[...card.children].filter(cell => !['DT','DD'].includes(cell.tagName) || cell.matches('.caption, .long, .program-memory'))
                  .map(cell => [cell.className || cell.tagName, Math.round(bounds(cell).width), cell.scrollWidth]),
                labelWidth:bounds(labels[0]).width, split, wrapped,
                tracks:getComputedStyle(card).gridTemplateColumns,
                belowRow:tipBox.top >= Math.max(rowBox.bottom,chartBox.bottom),
                fits:tipBox.left >= 0 && tipBox.right <= document.documentElement.clientWidth &&
                  tipBox.width <= parseFloat(getComputedStyle(card).maxWidth) + 1 &&
                  fitsValue('dd.folder'),
                charts:card.querySelectorAll('.program-memory svg').length,
                chartParts:[...card.querySelectorAll('.program-phase-name')].map(name => name.textContent),
                // Each peak label and the Now label is inside the chart and over no other text.
                badLabels:[...card.querySelectorAll('.program-peak text, .program-current-label')].filter(label => {
                  const box = bounds(label), frame = bounds(label.ownerSVGElement);
                  return box.left < frame.left || box.right > frame.right || box.top < frame.top - 1 || box.bottom > frame.bottom ||
                    [...label.ownerSVGElement.querySelectorAll('text')].some(other => { const taken = bounds(other); return other !== label &&
                      box.left < taken.right && box.right > taken.left && box.top + 2 < taken.bottom && box.bottom - 2 > taken.top; });
                }).map(label => label.textContent),
                fields:labels.map(label => [label.textContent, label.nextElementSibling?.textContent ?? '']),
                // nate, 12-01 (List 1086): the tooltip is as wide as its longest text line; the charts add no width.
                textWidth:(() => {
                  const charts = [...card.querySelectorAll(':scope > dd.program-memory')];
                  const full = bounds(card).width;
                  charts.forEach(chart => { chart.style.display = 'none'; });
                  const text = bounds(card).width;
                  charts.forEach(chart => { chart.style.display = ''; });
                  return [full, text];
                })(),
                cpu:labels.find(label => label.textContent === 'CPU used')?.nextElementSibling?.textContent,
                chartEdges:(() => {
                  const right = bounds(card).right - parseFloat(getComputedStyle(card).paddingRight);
                  return [...card.querySelectorAll(':scope > dd.program-memory, .program-phase svg')]
                    .filter(part => Math.abs(bounds(part).right - right) > 1).map(part => part.className.baseVal ?? part.className);
                })(),
                chartScale:[...card.querySelectorAll('.program-phase svg')]
                  .map(svg => Number((bounds(svg).width / svg.viewBox.baseVal.width).toFixed(3))),
                clip:{x:left+scrollX,y:top+scrollY,
                  width:Math.ceil(Math.max(tipBox.right,rowBox.right,chartBox.right))-left,
                  height:Math.ceil(Math.max(tipBox.bottom,rowBox.bottom,chartBox.bottom))-top,scale:1}};
            })()`);
            if (runningTipProof) console.log(JSON.stringify(layout));
            assert.equal(layout.cpu, '1,412 s', 'The running tooltip must show the exact CPU seconds of the run.');
            assert.deepEqual([layout.split,layout.fits,layout.charts,layout.chartEdges], [[],true,1,[]],
              'The running tooltip must keep words and values inside its columns. ' + JSON.stringify(layout));
            assert.deepEqual([layout.chartParts,layout.badLabels], [['Compile','Test'],[]],
              'The memory chart must show both parts, and each label must have free space.');
            // nate, 12-01 (List 1086): the row memory bar shows Uses, Build reserved and In queue cap, and the Step cell shows the call.
            const shownLabels = layout.fields.map(([label]) => label);
            for (const gone of ['Uses','+ Build reserved','= In queue cap','Call','Program memory','Done'])
              assert.ok(!shownLabels.includes(gone), `The running tooltip still shows ${gone}. ` + JSON.stringify(layout.fields));
            assert.deepEqual(layout.fields.find(([label]) => label === 'Building'), ['Building','830 of 843 units · 98.5%']);
            assert.ok(Math.abs(layout.textWidth[0] - layout.textWidth[1]) <= 1,
              'The charts must not make the running tooltip wider than its text. ' + JSON.stringify(layout.textWidth));
            if (width === 1440) {
              assert.deepEqual(layout.wrapped, [], 'The desktop tooltip must use one line for each label and the title.');
              assert.ok(layout.textWidth[0] <= 576.5, 'The desktop tooltip must be at most 36rem wide. ' + JSON.stringify(layout.textWidth));
              assert.ok(Math.abs(layout.textWidth[0] - Math.min(576, layout.longest)) <= 1,
                'The desktop tooltip must be as wide as its longest line. ' + JSON.stringify({card:layout.textWidth,
                  tip:layout.tooltip[0], longest:layout.longest, tracks:layout.tracks, lines:layout.lineWidths, other:layout.otherWidths}));
              assert.deepEqual(layout.chartScale, [1], 'The desktop chart must draw at its own width, so text keeps its size.');
            }
            if (capture) {
              assert.ok(layout.belowRow, 'The tooltip covers the running row in the screenshot.');
              const shot = await call('Page.captureScreenshot',
                {format:'png',captureBeyondViewport:true,clip:layout.clip});
              await writeFile(comparison ? resolve(comparison) : join(folder,'after-dark.png'),Buffer.from(shot.data,'base64'));
            }
          }
          const contents = [
            ['long title', {unit:'screen-population-diagnostics', name:'screen-population-diagnostics nextest hana',
              title:{unit:'screen-population-diagnostics',step:'nextest hana'}, caller:'screen-population-diagnostics',
              run_folder:{...run.run_folder, path:'/home/fixture/worktrees/hana/spd'}}],
            // The content of the approved picture (image cc96b29d35f6, 15:17 EST Dec 1).
            ['approved picture', {unit:'trunk', name:'trunk nextest hana', title:{unit:'trunk',step:'nextest hana'}, caller:'trunk',
              started_at:fixtureTime-60, progress:{...run.progress, done:842, total:843, percent:99.9},
              run_folder:{...run.run_folder, path:'/home/fixture/worktrees/hana/trunk/p212'}}]];
          await call('Emulation.setDeviceMetricsOverride',{width:1440,height:1400,deviceScaleFactor:1,mobile:false});
          for (const [content, change] of contents) {
            servedReading = {...base, walk:[{...run, ...change}], waiters:[], held_places:[]};
            await navigate('memory_live.html');
            const line = await evaluate(`(() => {
              const row = document.querySelector('.wrow[data-tip="${key}"]').getBoundingClientRect();
              showTip('${key}', row.left + 200, row.bottom + 8);
              const card = document.querySelector('#tip').firstElementChild;
              const labels = [...card.querySelectorAll(':scope > dt')];
              const oneLine = cell => { const range = document.createRange(); range.selectNodeContents(cell);
                return range.getClientRects().length <= 1 || range.getBoundingClientRect().height <= parseFloat(getComputedStyle(cell).lineHeight); };
              return {content:'${content}', width:card.getBoundingClientRect().width, longest:${longestTipLine}(card, labels),
                title:labels[0].textContent, wrapped:[...labels, card.querySelector(':scope > dd.title')].filter(cell => !oneLine(cell))
                  .map(cell => cell.textContent)};
            })()`);
            if (runningTipProof) console.log(JSON.stringify(line));
            assert.deepEqual(line.wrapped, [], 'The title and each label must stay on one line. ' + JSON.stringify(line));
            assert.ok(Math.abs(line.width - line.longest) <= 1,
              'The running tooltip must be as wide as its longest line. ' + JSON.stringify(line));
          }
          // nate, 12-06 (List 2472, picture 040cdaff4665): the run tooltip is narrow and stays inside the window
          // at each row position. A long value wraps onto more lines, and each value shows in full.
          // The run of nate's picture had no program memory, so no chart sized its tooltip.
          const words = 'Move the natemerge tests to the first place while AWS holds the account for the next run.';
          const {program_memory:_memory, ...plainRun} = run;
          servedReading = {...base, waiters:[], held_places:[], walk:[{...plainRun,
            run_folder:{...run.run_folder, path:'/home/fixture/build/claude/mac-linux/natemerge/test-all'},
            approved_move:{from_place:4, to_place:1, by:'nate', at:'14:30 PST', words, grant:false},
            machine_runs:[{started_at:run.started_at, ended_at:run.started_at + 240, aws_ended:true, ended_text:'17:41 EST'},
              {started_at:run.started_at + 300}]}]};
          for (const width of [1440, 600]) {
            await call('Emulation.setDeviceMetricsOverride',{width,height:1400,deviceScaleFactor:1,mobile:false});
            await navigate('memory_live.html');
            const placed = await evaluate(`(() => {
              const row = document.querySelector('.wrow[data-tip="${key}"]').getBoundingClientRect();
              const right = document.documentElement.clientWidth;
              return [20, right / 2, right - 20].map(x => {
                showTip('${key}', x, row.bottom + 8);
                const tip = document.querySelector('#tip'), card = tip.firstElementChild, box = tip.getBoundingClientRect();
                const lines = cell => { const range = document.createRange(); range.selectNodeContents(cell);
                  return new Set([...range.getClientRects()].map(line => Math.round(line.top))).size; };
                const approval = [...card.querySelectorAll(':scope > dt')].find(cell => cell.textContent === 'Approval')?.nextElementSibling;
                return {width:${width}, tooltipWidth:box.width, x:Math.round(x), inside:box.left >= 0 && box.right <= right,
                  full:[card, ...card.querySelectorAll(':scope > dd')].every(cell => cell.scrollWidth <= cell.clientWidth + 1),
                  approval:approval?.textContent, wrapped:[approval, card.querySelector(':scope > dd.folder')].every(cell => cell && lines(cell) > 1),
                  zoom:card.style.zoom};
              });
            })()`);
            assert.ok(placed.every(place => Math.abs(place.tooltipWidth - 376) <= 0.5),
              'The tooltip with long values must be 376 px wide. ' + JSON.stringify(placed));
            assert.ok(placed.every(place => place.inside && place.full && place.approval === words && place.wrapped && !place.zoom),
              'The run tooltip must stay inside the window and wrap long values in full. ' + JSON.stringify(placed));
          }
          servedReading = {...base, walk:[run], waiters:[], held_places:[]};
          // The tooltip is taller than a 540 px window.
          await call('Emulation.setDeviceMetricsOverride',{width:1440,height:540,deviceScaleFactor:1,mobile:false});
          await navigate('memory_live.html');
          const short = await evaluate(`(() => {
            const row = document.querySelector('.wrow[data-tip="${key}"]').getBoundingClientRect();
            showTip('${key}', row.left + 200, row.bottom + 8);
            const tooltip = document.querySelector('#tip'), card = tooltip.firstElementChild;
            return {cardClipped:card.scrollHeight > card.clientHeight + 1,
              tipScrolls:tooltip.scrollHeight > tooltip.clientHeight + 1,
              fits:tooltip.getBoundingClientRect().bottom <= document.documentElement.clientHeight};
          })()`);
          assert.deepEqual(short, {cardClipped:false, tipScrolls:true, fits:true},
            'In a short window the running tooltip must scroll, never clip its charts. ' + JSON.stringify(short));
          // The New item dialog opens at the press. It gets only chart values that this opening of the tooltip read;
          // values that are not here yet come later. test_new_item_dialog.py checks the dialog with late evidence.
          await navigate('memory_live.html');
          await evaluate(`(() => {
            const evidenceLimits = window.reviewNewItem?.evidenceLimits ?? {tipEntries:64, label:200, title:200, text:400};
            const hasChart = ({evidence, tipPreview}) => ['Compile · Reserved', 'Test · Now'].map(label =>
              evidence.tip.some(entry => entry.label === label) && tipPreview.textContent.includes(label));
            window.reviewNewItem = {evidenceLimits, open:options => {
              window.opened.push({now:hasChart(options), later:options.laterEvidence?.then(added => added && hasChart(added))});
              return null;
            }};
            window.pressNewItem = () => {
              window.opened = [];
              document.querySelector('tr[data-tip="${key}"] .row-add').click();
              return {opened:window.opened.length, now:window.opened[0]?.now, waits:!!window.opened[0]?.later, tip:tips.key() ?? ''};
            };
            window.openChart = async () => {
              const row = document.querySelector('.wrow[data-tip="${key}"]').getBoundingClientRect();
              showTip('${key}', row.left + 200, row.bottom + 8);
              await programChart.reading;
            };
          })()`);
          const noChart = [false, false], withChart = [true, true];
          const checkHeldPress = async (step, expected) => {
            let release;
            chartReads = 0;
            chartHold = new Promise(resolve => { release = resolve; });
            assert.deepEqual(await evaluate('pressNewItem()'), {opened:1, now:noChart, waits:true, tip:''},
              step + ': the dialog must open before the chart reply, without chart values.');
            release();
            chartHold = undefined;
            assert.deepEqual(await evaluate('(async () => ({later:await opened[0].later, opened:opened.length, tip:tips.key() ?? ""}))()'),
              {later:expected, opened:1, tip:''}, step + ': the chart reply must only give the later evidence.');
            assert.equal(chartReads, 1, step + ': the press must read the chart file one time.');
          };
          await checkHeldPress('No open tooltip', withChart);
          assert.deepEqual(await evaluate('(async () => { await openChart(); return pressNewItem(); })()'),
            {opened:1, now:withChart, waits:false, tip:''}, 'The chart of the open tooltip must go in at once.');
          await checkHeldPress('Chart of an earlier opening', withChart);
          await evaluate("latest.walk[0].program_memory = 'program_memory/missing.json'");
          await checkHeldPress('Failed read', null);
        } finally {
          servedReading = base;
          await call('Emulation.setDeviceMetricsOverride',{width:desktopWidth,height:1200,deviceScaleFactor:1,mobile:false});
        }
      }

      async function checkHeadcounts(navigate, evaluate, call) {
        const headingReading = structuredClone(readings.queued_none);
        const toolsBytes = 6 * 1024 ** 3;
        Object.assign(headingReading.ram, {build_tools_bytes:toolsBytes,rust_analyzer_bytes:toolsBytes,
          sccache_bytes:0,other_build_tools_bytes:0});
        const local = base.walk.find(row => row.queued && !row.ci);
        const aws = readings.cloud.walk.find(row => row.kind === 'cloud');
        const mac = readings.mac_three.walk.find(row => row.kind === 'mac-build');
        const macStatus = readings.mac_failed.walk.find(row => row.kind === 'mac-unavailable');
        assert.ok(local && aws && mac && macStatus);
        headingReading.walk = [local, aws, mac, {...local, queued:false, key:'untracked-step'}];
        const headerState = `({
          running:document.querySelector('[data-tip="walkhead"]').textContent,
          queued:document.querySelector('#walk .queue-title')?.textContent ?? '',
          tools:document.querySelector('#walk .wrow.tools .name')?.textContent ?? '',
          // List 1092: Free moved from its own row to the Waiting title, where its amount reads "Free <amount>".
          free:(document.querySelector('#walk .wrow.room .name')
            ?? document.querySelector('#walk .queue-head .free-amount'))?.textContent.split(' ')[0]
        })`;
        const captureHeadings = async name => {
          await evaluate("document.querySelector('[data-tip=walkhead]').scrollIntoView({block:'center'})");
          const clip = await evaluate(`(() => {
            const section = document.querySelector('[data-tip="walkhead"]').closest('section').getBoundingClientRect();
            const queue = document.querySelector('#walk .queue-title').getBoundingClientRect();
            return {x:section.left,y:section.top+scrollY,width:section.width,height:queue.bottom-section.top+8,scale:1};
          })()`);
          const shot = await call('Page.captureScreenshot',{format:'png',captureBeyondViewport:true,clip});
          await writeFile(join(folder,`${name}-dark.png`),Buffer.from(shot.data,'base64'));
        };
        await call('Emulation.setEmulatedMedia', {features:[{name:'prefers-color-scheme',value:'dark'}]});
        await call('Emulation.setDeviceMetricsOverride', {width:gateMode ? 1400 : 1440,height:1100,deviceScaleFactor:1,mobile:false});
        servedReading = headingReading;
        if (headcountComparison) {
          assert.ok(beforePage, 'The header comparison needs the previous page.');
          await navigate('before.html');
          assert.deepEqual(await evaluate(headerState), {running:'Running, in start order',
            queued:'Queued, in order of submission',tools:'Build tools',free:'Free'});
          await captureHeadings('before');
        }
        await navigate('memory_live.html');
        assert.deepEqual(await evaluate(headerState), {running:'Running, in start order (3)',
          queued:'Queued, in order of submission (4)',tools:'',free:'Free'});
        if (headcountComparison) await captureHeadings('after');
        await evaluate('window.render = window.renderReading');
        for (const [walk, count, queued] of [
          [[local, aws, macStatus], 2, 'Queued, in order of submission (2)'],
          [[local], 1, 'Queued, in order of submission (1)'],
          [[macStatus], 0, 'Queued, in order of submission (0)'],
        ]) {
          servedReading = {...headingReading, walk, waiters:headingReading.waiters.slice(0,count)};
          await evaluate('pageRefresh.refresh(true)');
          assert.deepEqual(await evaluate(headerState), {
            running:`Running, in start order (${walk.filter(row=>row.kind!=='mac-unavailable').length})`,
            queued,tools:'',free:'Free'});
          assert.deepEqual(await evaluate(`[
            document.querySelectorAll('#walk .wrow.wait').length,
            document.querySelectorAll('#walk tr.wait').length
          ]`), [count, count]);
        }
      }

      async function captureApprovedAwsCosts(evaluate, call) {
        await call('Emulation.setEmulatedMedia', {features:[{name:'prefers-color-scheme',value:'dark'}]});
        await call('Emulation.setDeviceMetricsOverride', {width:1440,height:1400,deviceScaleFactor:1,mobile:false});
        const shown = await evaluate(`(() => {
          const pane = document.querySelector('#aws-costs');
          const row = date => pane.querySelector('tr[data-period="day-' + date + '"]');
          row('2026-11-23').querySelector('button').click();
          row('2026-11-19').querySelector('button').click();
          const detail = pane.querySelector('[data-aws-day="2026-11-19"]');
          const hana = [...detail.querySelectorAll('[data-aws-group] button')]
            .find(button => button.textContent.trim() === 'Hana check and lint');
          hana.click();
          const box = pane.getBoundingClientRect();
          const idle = [...detail.querySelectorAll('.aws-run-scroll tbody tr')]
            .find(row => row.cells[0].textContent === 'Hana machine with no run');
          return {text:pane.innerText, idleTime:idle.cells[idle.cells.length - 2].textContent, counts:[23,22,21].map(day =>
            [...row('2026-11-' + day).cells].slice(1,3).map(cell => cell.textContent.trim())),
            clip:{x:0,y:Math.floor(box.top+scrollY)-16,width:innerWidth,height:Math.ceil(box.height)+32,scale:1}};
        })()`);
        assert.match(shown.text, /In Pacific time, a day starts at 4:00 PM/);
        assert.match(shown.text, /No AWS read since Nov 19: AWS refuses the key/);
        assert.deepEqual(shown.counts, Array.from({length:3}, () => ['0','~$0.94']));
        assert.equal(shown.idleTime, '2h 22m');
        const shot = await call('Page.captureScreenshot', {format:'png',captureBeyondViewport:true,clip:shown.clip});
        const name = 'awscosts-main-dark.png';
        await writeFile(join(folder,name), Buffer.from(shot.data,'base64'));
        return [name];
      }

      async function captureAwsCosts(evaluate, call, liveDay = null) {
        await call('Emulation.setEmulatedMedia', {features:[{name:'prefers-color-scheme',value:'dark'}]});
        await call('Emulation.setDeviceMetricsOverride', {width:1400,height:1400,deviceScaleFactor:1,mobile:false});
        const capture = async name => {
          const clip = await evaluate(`(() => {
            const r = document.querySelector('#aws-costs').getBoundingClientRect();
            return {x:r.left+scrollX, y:r.top+scrollY, width:r.width, height:r.height, scale:1};
          })()`);
          const shot = await call('Page.captureScreenshot',{format:'png',captureBeyondViewport:true,clip});
          await writeFile(join(folder,name+'.png'),Buffer.from(shot.data,'base64'));
        };
        if (liveDay) {
          const result = await evaluate(`(() => {
            const pane = document.querySelector('#aws-costs');
            const detail = pane.querySelector('[data-aws-day="' + ${JSON.stringify(liveDay)} + '"]');
            const day = awsCostReport.days.find(day => day.day === detail.dataset.awsDay);
            const dayCents = awsCents(day.amount_usd);
            const select = group => detail.querySelector('[data-aws-group-by="' + group + '"]').click();
            const tableTotal = group => {
              select(group);
              const rows = [...detail.querySelectorAll('.aws-group-scroll > table > tbody > tr')];
              const total = rows.pop();
              const cents = row => awsCents(row.cells[3].textContent.replace(/[~$,]/g, ''));
              const sum = rows.reduce((amount, row) => amount + cents(row), 0);
              return {sum, displayed:cents(total)};
            };
            const totals = Object.fromEntries(['region', 'machine', 'job'].map(group => [group, tableTotal(group)]));
            const hana = [...detail.querySelectorAll('tr[data-aws-group] button')]
              .find(button => button.textContent.trim() === 'Hana check and lint');
            const hanaCells = hana.closest('tr').cells;
            const groupTime = hanaCells[2].textContent;
            const hanaRuns = day.runs_list.filter(run => run.kind === 'hana');
            const expectedGroupTime = hanaRuns.length
              ? completedDuration(hanaRuns.reduce((total, run) => total + run.seconds, 0)) : '—';
            const perRun = hanaCells[4].textContent;
            const totalTime = detail.querySelector('.aws-total-row').cells[2].textContent;
            hana.click();
            const expanded = detail.querySelector('.aws-group-detail');
            const rows = [...expanded.querySelectorAll('.aws-run-scroll > table > tbody > tr')];
            const idle = rows.filter(row => row.cells[0].textContent === 'Hana machine with no run');
            const csv = awsRunsCsv(awsCostReport.days).split('\\r\\n');
            const ids = awsCostReport.days.flatMap(day => day.runs_list.map(run => run.id));
            pane.scrollIntoView({block:'start'});
            return {group:hana.textContent.trim(), runs:rows.length - idle.length, expectedRuns:day.hana.runs,
              groupTime, expectedGroupTime, perRun, totalTime, idleTimes:idle.map(row => row.cells[row.cells.length - 2].textContent),
              expectedIdleTime:day.hana.idle_seconds == null ? '—' : completedDuration(day.hana.idle_seconds),
              idleRows:idle.length, expectedIdleRows:Number(awsCents(day.hana.idle_usd) !== 0), dayCents, totals,
              csvHeader:csv[0], csvRows:csv.length - 2,
              recordedRuns:new Set(ids).size, hasRunIds:ids.every(Boolean)};
          })()`);
          const reconciled = Object.values(result.totals).every(({sum, displayed}) =>
            sum === result.dayCents && displayed === result.dayCents);
          if (!reconciled || result.runs !== result.expectedRuns || result.idleRows !== result.expectedIdleRows ||
              result.groupTime !== result.expectedGroupTime || result.idleTimes.some(time => time !== result.expectedIdleTime) ||
              !result.hasRunIds || result.csvRows !== result.recordedRuns) {
            throw new Error('The live Day image or CSV is incomplete. ' + JSON.stringify(result));
          }
          const name = 'aws-cost-day-live-dark-6';
          await capture(name);
          console.log(JSON.stringify({day:liveDay, ...result}));
          const historical = await evaluate(`(() => {
            const current = ${JSON.stringify(liveDay)};
            const day = '2026-11-07';
            const periodButton = date => document.querySelector('tr[data-period="day-' + date + '"] button');
            periodButton(current).click();
            if (!periodButton(day)) document.querySelector('#aws-older').click();
            periodButton(day).click();
            const detail = document.querySelector('[data-aws-day="' + day + '"]');
            return [...detail.querySelectorAll('.aws-group-scroll > table > tbody > tr')].map(row =>
              [row.cells[0].textContent.trim(), row.cells[3].textContent]);
          })()`);
          const historicalName = 'aws-cost-nov7-dark';
          await capture(historicalName);
          console.log(JSON.stringify({day:'2026-11-07', charges:historical}));
          return [name + '.png', historicalName + '.png'];
        }
        await evaluate(`(() => {
          const pane = document.querySelector('#aws-costs');
          pane.scrollIntoView({block:'start'});
          const date = pane.querySelector('[data-tip="aws-cost:day-2026-11-16"]');
          const bounds = date.getBoundingClientRect();
          showTip(date.dataset.tip, bounds.right, bounds.top);
          const tip = document.querySelector('#tip');
          showTip(date.dataset.tip, bounds.right + 22 + tip.offsetWidth / 2, bounds.bottom + tip.offsetHeight);
        })()`);
        await capture('aws-cost-day-dark');
        await evaluate(`(() => {
          const pane = document.querySelector('#aws-costs');
          pane.querySelector('[data-aws-view="month"]').click();
        })()`);
        await capture('aws-cost-month-open-dark');
        return ['aws-cost-day-dark.png', 'aws-cost-month-open-dark.png'];
      }

      async function checkAwsCosts(evaluate, drillDown) {
        const summary = await evaluate(`(() => {
          const pane = document.querySelector('#aws-costs');
          const lines = [...pane.querySelectorAll('.aws-total-value')].map(tile => tile.textContent.trim());
          const body = pane.innerText.replace(/\\s+/g, ' ');
          return {lines, body,
            days:pane.querySelectorAll('tr[data-period]').length, open:pane.querySelector('.aws-toggle').getAttribute('aria-expanded')};
        })()`);
        assert.deepEqual(summary.lines, ['~$5.25 of $35.00 limit','~$9.03','~$104.47 of $400.00 limit']);
        assert.equal(summary.days,14);
        assert.equal(summary.open,'true');
        assert.match(summary.body, /AWS amounts read Wed Nov 18, 1:43 PM EST/);
        assert.match(summary.body, /Thu Nov 19 · started Wed 7:00 PM EST · ends Thu 7:00 PM EST/);
        assert.match(summary.body, /In Eastern time, a day starts at 7:00 PM on the day before and ends at 7:00 PM\./);
        assert.match(summary.body, /The next AWS read is due Thu Nov 19, 12:43 PM EST/);
        assert.match(summary.body, /Group by.*Download CSV.*Hana check and lint.*Costs with no run.*Total 193/);
        assert.match(summary.body, /Kept resources now cost \$28.20 each month/);
        assert.doesNotMatch(summary.body, /\bgate\b|targeted test/i);
        if (!drillDown) return;
        const result = await evaluate(`(async () => {
          const pane = document.querySelector('#aws-costs');
          const select = view => pane.querySelector('[data-aws-view="' + view + '"]').click();
          const content = pane.querySelector('.aws-rule');
          renderReport(structuredClone(latest.report));
          const sameContent = content === pane.querySelector('.aws-rule');
          const row = id => pane.querySelector('tr[data-period="' + id + '"]');
          const open = id => row(id).querySelector('button').click();
          const panel = id => pane.querySelector('[data-aws-period-detail="' + id + '"]');
          const showPeriods = id => panel(id).querySelector('[data-aws-period-view="periods"]').click();
          const chart = id => [...panel(id).querySelectorAll('.aws-bill-slot')].map(slot => slot.getAttribute('aria-label'));
          const fields = key => {
            const trigger = pane.querySelector('[data-tip="aws-cost:' + key + '"]');
            const box = trigger.getBoundingClientRect();
            showTip(trigger.dataset.tip, box.left, box.bottom);
            return [...document.querySelectorAll('#tip dl.tip dt')].map(term => [term.textContent, term.nextElementSibling.textContent]);
          };
          const dayLimit = fields('day-limit');
          const monthLimit = fields('month-limit');
          const dayTip = fields('day-2026-11-19');
          hideTip();
          pane.querySelector('#aws-older').click();
          const count = pane.querySelectorAll('tr[data-period]').length;
          const missing = row('day-2026-11-03').cells[2].textContent.trim();
          const zero = [row('day-2026-11-02').cells[2], row('day-2026-11-02').cells[4]].map(cell => cell.textContent.trim());
          pane.querySelector('#aws-older').click();
          const detail = pane.querySelector('[data-aws-day="2026-11-19"]');
          const groupBy = group => detail.querySelector('[data-aws-group-by="' + group + '"]').click();
          const groupButton = label => [...detail.querySelectorAll('tr[data-aws-group] button')]
            .find(button => button.textContent.trim() === label);
          groupButton('integrate').click();
          const runCount = detail.querySelectorAll('.aws-group-detail tbody tr').length;
          const runFields = [...detail.querySelector('.aws-group-detail tbody tr').cells].slice(1).map(cell => cell.textContent);
          groupButton('integrate').click();
          groupButton('Hana check and lint').click();
          const hanaCells = groupButton('Hana check and lint').closest('tr').cells;
          const hanaTime = hanaCells[2].textContent;
          const hanaPerRun = hanaCells[4].textContent;
          const totalTime = detail.querySelector('.aws-total-row').cells[2].textContent;
          const hanaDetails = [...detail.querySelectorAll('.aws-group-detail tbody tr')].map(row => row.cells[7].textContent);
          const groupNames = () => [...detail.querySelectorAll('tr[data-aws-group] button')].map(button => button.textContent.trim());
          const idleCharge = () => [...detail.querySelectorAll('.aws-group-scroll > table > tbody > tr')]
            .find(row => row.cells[0].textContent === 'Hana machine with no run').cells[2].textContent;
          groupBy('region');
          const regions = groupNames();
          const idleTimes = [idleCharge()];
          groupBy('machine');
          const machines = groupNames();
          idleTimes.push(idleCharge());
          groupBy('unit');
          const units = groupNames();
          idleTimes.push(idleCharge());
          groupBy('none');
          const rawRows = detail.querySelectorAll('.aws-run-scroll tbody tr').length;
          groupBy('bill');
          const missingBill = detail.querySelector('.aws-run-content').textContent.trim();
          groupBy('job');
          open('day-2026-11-19');
          select('week');
          const week = [...row('week-2026-11-16').cells].slice(1,3).map(cell => cell.textContent);
          const weekChart = chart('week-2026-11-16');
          select('month');
          const monthId = 'month-2026-11-01';
          const weekId = 'week-2026-11-16';
          const month = [...row(monthId).cells].slice(1,3).map(cell => cell.textContent);
          const monthChart = chart(monthId);
          const monthPanel = panel(monthId);
          const monthNote = monthPanel.querySelector('.aws-bill-categories .aws-note').textContent;
          const monthControls = [...monthPanel.querySelectorAll('[data-aws-period-view]')]
            .map(button => [button.textContent, button.getAttribute('aria-pressed')]);
          const categoryBars = monthPanel.querySelectorAll('.aws-bill-categories i, .aws-bill-categories .aws-bar').length;
          showPeriods(monthId);
          open(weekId);
          showPeriods(weekId);
          open('day-2026-11-17');
          const billedDay = pane.querySelector('[data-aws-day="2026-11-17"]');
          const billed = billedDay.innerText.replace(/\\s+/g, ' ');
          const firstGroup = billedDay.querySelector('[data-aws-group-by]');
          firstGroup.click();
          const categoryList = billedDay.querySelector('.aws-bill-categories');
          const billState = categoryList.querySelector('.aws-state').textContent;
          const categoryRows = [...categoryList.querySelector('tbody').rows]
            .map(row => [...row.cells].map(cell => cell.textContent.trim()));
          categoryList.querySelector('tbody button').click();
          const machineDetail = [...billedDay.querySelector('.aws-group-detail tbody tr').cells]
            .map(cell => cell.textContent);
          select('year');
          const yearId = 'year-2026-01-01';
          const year = [...row(yearId).cells].slice(1,3).map(cell => cell.textContent);
          const yearChart = chart(yearId);
          select('day');
          const savedDay = row('day-2026-11-19').querySelector('button').getAttribute('aria-expanded');
          select('month');
          const savedMonthDay = row('day-2026-11-17').querySelector('button').getAttribute('aria-expanded');
          select('day');
          open('day-2026-11-19');
          return {sameContent,dayLimit,monthLimit,dayTip,count,missing,zero,runCount,runFields,hanaTime,hanaPerRun,hanaDetails,
            totalTime,regions,machines,units,idleTimes,rawRows,week,month,year,billed,savedDay,savedMonthDay,
            weekChart,monthChart,yearChart,monthNote,monthControls,categoryBars,firstGroup:firstGroup.textContent,
            billState,categoryRows,machineDetail,missingBill};
        })()`);
        assert.equal(result.sameContent,true);
        assert.deepEqual(result.dayLimit, [['Daily limit',''],['Limit','$35.00'],
          ['Starts again','Thu Nov 19, 7:00 PM EST']]);
        assert.deepEqual(result.monthLimit, [['Monthly limit',''],['Limit','$400.00'],
          ['Starts again','Mon Nov 30, 7:00 PM EST']]);
        assert.deepEqual(result.dayTip, [['Thu Nov 19 (UTC)',''],['Starts','Wed Nov 18, 7:00 PM EST'],
          ['Ends','Thu Nov 19, 7:00 PM EST']]);
        assert.deepEqual([result.count,result.missing,result.runCount,result.rawRows], [18,'no record',84,196]);
        assert.deepEqual(result.zero, ['$0.00','Billed, not final']);
        assert.deepEqual(result.runFields, ['integrate','report','us-east-1','us-east-1a','c7i.8xlarge','Spot','9m','~$0.02']);
        assert.equal(result.hanaTime, '21s');
        assert.equal(result.hanaPerRun, '—');
        assert.equal(result.totalTime, '1d 5h');
        assert.deepEqual(result.hanaDetails, ['0s','1s','2s','3s','4s','5s','6s','2h 22m']);
        assert.deepEqual(result.idleTimes, Array(3).fill('2h 22m'));
        assert.deepEqual(result.regions, ['us-east-1','us-west-2']);
        assert.deepEqual(result.machines, ['c7i.8xlarge','m7a.8xlarge']);
        assert.deepEqual(result.units, ['report','Unit not recorded']);
        assert.deepEqual(result.week,['934','~$19.87']);
        assert.deepEqual(result.month,['2,986','~$104.47']);
        assert.deepEqual(result.year,result.month);
        assert.equal(result.weekChart.length,7);
        assert.equal(result.weekChart[1],'2026-11-17 · $2.53 · Billed, not final');
        assert.equal(result.monthChart.length,30);
        assert.equal(result.monthChart[16],result.weekChart[1]);
        assert.equal(result.monthChart[17],'2026-11-18 · No AWS amount');
        assert.equal(result.yearChart.length,12);
        assert.equal(result.yearChart[10],'November 2026 · $5.59 · Billed, not final');
        assert.match(result.monthNote,/2 of 18 days billed/);
        assert.deepEqual(result.monthControls,[['Bill categories','true'],['Weeks','false']]);
        assert.equal(result.categoryBars,0);
        assert.equal(result.firstGroup,'Bill category');
        assert.equal(result.billState,'Billed, not final');
        assert.deepEqual(result.categoryRows,[['Machines','$1.20','47.6%'],['AWS API requests','$0.89','35.3%'],
          ['AmazonCloudWatch','$0.43','17.1%'],['Total','$2.53','100%']]);
        assert.deepEqual(result.machineDetail,['c7i.8xlarge','us-east-1','$1.20']);
        assert.equal(result.missingBill,'AWS has no amount for this day yet.');
        assert.match(result.billed,/Job not recorded/);
        assert.match(result.billed,/Runs before Thu Nov 19 have no unit record\./);
        assert.doesNotMatch(result.billed,/Our estimate before the AWS amount/);
        assert.deepEqual([result.savedDay,result.savedMonthDay],['false','true']);
      }

      async function checkPage(navigate, evaluate, call) {
        const readPixel = async (x, y) => {
          const clip = {x:Math.floor(x),y:Math.floor(y),width:1,height:1,scale:1};
          const shot = await call('Page.captureScreenshot', {format:'png',captureBeyondViewport:true,clip});
          return pngPixels(Buffer.from(shot.data,'base64'))(0,0);
        };
        const saveScreenshot = async (name, options = {}, enabled = comparisonImages) => {
          if (!enabled) return;
          const shot = await call('Page.captureScreenshot', {format:'png', ...options});
          await writeFile(join(folder,name+'.png'),Buffer.from(shot.data,'base64'));
        };
        await navigate('memory_live.html');
        // The user, 11-16: space pauses every update, a tooltip still opens, and space again resumes.
        const pressSpace = async () => {
          for (const type of ['keyDown','keyUp'])
            await call('Input.dispatchKeyEvent',{type,code:'Space',key:' ',windowsVirtualKeyCode:32,nativeVirtualKeyCode:32});
        };
        // A reading that fails after the pause leaves the page as it was.
        await evaluate(`(()=>{
          window.proofRead=window.fetch;
          window.fetch=()=>new Promise((_,reject)=>{window.proofFail=reject;});
          window.proofPending=pageRefresh.refresh(true);
          scrollTo(0,0);
        })()`);
        await pressSpace();
        const lateFailure = await evaluate(`(async()=>{
          window.proofFail(new Error('proof'));
          await window.proofPending;
          const read=window.proofRead;
          window.proofFetches=0;
          window.fetch=(...request)=>{window.proofFetches++;return read(...request);};
          const line=document.querySelector('[data-page-status]');
          return {state:line.dataset.state,reason:line.querySelector('[data-status-reason]').textContent};
        })()`);
        assert.deepEqual(lateFailure,{state:'Paused',reason:'Press space to resume.'},'A reading that fails after the pause changes the page.');
        // A report that arrives after the pause leaves the charts as they were.
        const lateReport = await evaluate(`(async()=>{
          const draw=window.renderReport, version=reportVersion;
          let drawn=0;
          window.renderReport=()=>{drawn++;};
          await readReport('proof-late');
          window.renderReport=draw;
          window.proofFetches=0;
          return {drawn,kept:reportVersion===version};
        })()`);
        assert.deepEqual(lateReport,{drawn:0,kept:true},'A report that arrives after the pause changes the charts.');
        const pausedPage = await evaluate(`(async()=>{
          const line=document.querySelector('[data-page-status]');
          const word=line.querySelector('[data-status-word]');
          const visibility={checkVisibilityCSS:true,checkOpacity:true};
          const shown=line.dataset.state==='Paused'&&word.textContent==='Paused'
            &&line.checkVisibility(visibility)&&word.checkVisibility(visibility);
          await pageRefresh.refresh();
          await reloadWhenPageChanges();
          const pill=document.querySelector('#pill').getBoundingClientRect();
          return {shown,fetches:window.proofFetches,pill:{x:pill.left+pill.width/2,y:pill.top+pill.height/2}};
        })()`);
        assert.ok(pausedPage.shown,'Space does not show the Paused state.');
        assert.equal(pausedPage.fetches,0,'A paused page still reads.');
        await call('Input.dispatchMouseEvent',{type:'mouseMoved',x:pausedPage.pill.x,y:pausedPage.pill.y});
        const pausedTip = await evaluate(`(()=>{
          const tip=document.querySelector('#tip');
          const on=tip.classList.contains('on');
          if (!${comparisonImages}) return {on};
          const boxes=[tip,document.querySelector('#paused'),document.querySelector('[data-page-status]')].map(item=>item.getBoundingClientRect());
          const left=Math.min(...boxes.map(box=>box.left))-12, top=Math.min(...boxes.map(box=>box.top))-12;
          const right=Math.max(...boxes.map(box=>box.right))+12, bottom=Math.max(...boxes.map(box=>box.bottom))+12;
          return {on,clip:{x:Math.max(0,left),y:Math.max(0,top),width:right-Math.max(0,left),height:bottom-Math.max(0,top),scale:1}};
        })()`);
        assert.ok(pausedTip.on,'A paused page opens no tooltip.');
        await saveScreenshot('paused-tooltip-dark-desktop',{clip:pausedTip.clip});
        await call('Input.dispatchMouseEvent',{type:'mouseMoved',x:4,y:4});
        await pressSpace();
        const resumedPage = await evaluate(`(async()=>{
          await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
          return {state:document.querySelector('[data-page-status]').dataset.state,fetches:window.proofFetches};
        })()`);
        assert.equal(resumedPage.state,'Live','Space does not restore the Live state.');
        assert.ok(resumedPage.fetches>0,'Space does not resume reading.');

        const oldReport = await evaluate(`(async()=>{
          await reportRequest;
          const draw=window.renderReport, fetchBefore=window.fetch, version=reportVersion;
          const report=Promise.withResolvers(), queue=Promise.withResolvers();
          let drawn=0, reportReads=0, queueReads=0;
          window.renderReport=()=>{drawn++;};
          window.fetch=(url,...args)=>{
            if (url==='report.json?v=proof-before-pause') {
              reportReads++;
              return report.promise;
            }
            if (url==='memory.json') {
              queueReads++;
              return queue.promise;
            }
            return fetchBefore(url,...args);
          };
          try {
            const pending=loadReport('proof-before-pause');
            setPaused(true);
            setPaused(false);
            report.resolve(new Response('{}'));
            await pending;
            return {drawn,kept:reportVersion===version,resumed:!paused,reportReads,queueReads};
          } finally {
            pageRefresh.abandon();
            queue.resolve(new Response(null,{status:503}));
            window.fetch=fetchBefore;
            window.renderReport=draw;
          }
        })()`);
        assert.deepEqual(oldReport,{drawn:0,kept:true,resumed:true,reportReads:1,queueReads:1},
          'A report from before the pause changes the charts after resume.');

        const comparisons = [];
        const proofs = [];
        // An over-cap reading takes more than the cap total, so its legend rows exceed that total.
        const proofTip = (kind, index, reading = currentFixture) => kind + ':' + (kind === 'row' ? reading.walk : reading.waiters)[index].key;
        const show = async (reading, clearTip=true, legendSums=true) => {
          for (const [kind, rows] of [['run', reading.walk], ['wait', reading.waiters]]) {
            const seen = new Set();
            for (const row of rows) {
              row.key ??= `proof-${kind}-${row.pid ?? row.name}`;
              if (seen.has(row.key)) row.key += '-process-' + row.pid;
              seen.add(row.key);
            }
          }
          currentFixture = reading;
          const totals=await evaluate(`(async () => {
          ${clearTip ? "hideTip();" : ""}
          document.body.classList.remove('queue-unavailable');
          const data = ${JSON.stringify(reading)};
          latest = data;
          if (typeof runningRowsFor === 'function') runningRows = runningRowsFor(data, true, performance.now());
          window.renderReading(data);
          renderReport(data.report);
          fitLabels();
          await document.fonts.ready;
          await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
          return [...document.querySelectorAll('.legend-group')].map(group=>({
            name:group.querySelector('.group-head .name').textContent,
            total:group.querySelector(':scope > .group-head .v,:scope > .row.total .v').textContent,
            rows:[...group.querySelectorAll(':scope > .row:not(.in):not(.total)')]
              .filter(row=>!row.hidden&&row.dataset.tip!=='shortfall')
              .map(row=>row.querySelector('.v').textContent)}));
          })()`);
          for(const group of legendSums?totals:[]) {
            if(group.total==='unavailable') continue;
            const amount=text=>text==='unavailable' ? 0 : memoryTenths(text);
            const sum=group.rows.reduce((total,text)=>total+amount(text),0);
            assert.equal(amount(group.total),sum,
              'A legend total differs from its rows: '+JSON.stringify(group));
          }
          return true;
        };
        // The same step keeps its screen position and hover after work above it changes.
        // The last twelve steps stay below the moved ones, so the page can scroll to keep the viewed step in place.
        const steady = structuredClone(base);
        steady.waiters = Array.from({length: 24}, (_, index) => ({...steady.waiters[0],
          key: 'steady-wait-' + index, pid: 8000 + index, name: 'steady waiting ' + index}));
        servedReading = steady;
        await call('Emulation.setDeviceMetricsOverride', {width:1400,height:700,deviceScaleFactor:1,mobile:false});
        await navigate(!gateMode && process.env.STEADY_BASELINE ? 'before.html' : 'memory_live.html');
        const beforeSteady = await evaluate(`(() => {
          const row = document.querySelector('.wrow[data-tip="wait:steady-wait-3"]');
          window.scrollBy(0, row.getBoundingClientRect().top - 200);
          const key = row.dataset.tip;
          const table = document.querySelector('tr[data-tip="'+key+'"]');
          table.focus({preventScroll:true});
          document.querySelector('#swaprows .smaller details').open = true;
          showTip(key, 700, 500);
          window.render = window.renderReading;
          return {top:row.getBoundingClientRect().top, key, readAt:latest.read_at, tip:document.querySelector('#tip').innerText,
            tipTop:document.querySelector('#tip').style.top,tipLeft:document.querySelector('#tip').style.left};
        })()`);
        const changedSteady = structuredClone(steady);
        changedSteady.walk.unshift(...[1,2].map(index => ({...changedSteady.walk.find(row=>row.queued),
          key:'steady-new-'+index, pid:9000+index, name:'new running '+index})));
        changedSteady.waiters = [...changedSteady.waiters.slice(6,12), ...changedSteady.waiters.slice(0,6),
          ...changedSteady.waiters.slice(12)];
        servedReading = changedSteady;
        const afterSteady = await evaluate(`(async () => {
          await pageRefresh.refresh(true);
          await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
          const row = document.querySelector('.wrow[data-tip="wait:steady-wait-3"]');
          return {top:row.getBoundingClientRect().top,key:row.dataset.tip,readAt:latest.read_at,tip:document.querySelector('#tip').innerText,
            tipTop:document.querySelector('#tip').style.top,tipLeft:document.querySelector('#tip').style.left,
            focus:document.activeElement.dataset.tip,details:document.querySelector('#swaprows .smaller details').open};
        })()`);
        const steadyResult = {before:beforeSteady,after:afterSteady,delta:afterSteady.top-beforeSteady.top};
        assert.equal(beforeSteady.readAt,steady.read_at);
        assert.equal(afterSteady.readAt,changedSteady.read_at);
        if (comparisonImages) await writeFile(join(folder,'steady-refresh.json'),JSON.stringify(steadyResult,null,2)+'\n');
        assert.ok(Math.abs(steadyResult.delta)<1,'The viewed waiting step moves during refresh: '+JSON.stringify(steadyResult));
        assert.equal(afterSteady.key,beforeSteady.key);
        assert.equal(afterSteady.tip,beforeSteady.tip,'The open hover changes to another step.');
        assert.equal(afterSteady.tipTop,beforeSteady.tipTop);
        assert.equal(afterSteady.tipLeft,beforeSteady.tipLeft);
        assert.equal(afterSteady.focus,beforeSteady.key);
        assert.ok(afterSteady.details,'The open details closes during refresh.');
        // Removing that step clears its hover without borrowing the next step.
        servedReading = {...changedSteady,waiters:changedSteady.waiters.filter(row=>row.key!=='steady-wait-3')};
        assert.equal(await evaluate("(async()=>{await pageRefresh.refresh(true);return document.querySelector('#tip').classList.contains('on')})()"), false);
        // A focused row out of view does not anchor the page: the first row in view keeps its place.
        servedReading = steady;
        const outOfView = await evaluate(`(async () => {
          await pageRefresh.refresh(true);
          hideTip();
          // The reorder moves step 6 up six places and step 0 down six places.
          const viewed = document.querySelector('.wrow[data-tip="wait:steady-wait-6"]');
          window.scrollBy(0, viewed.getBoundingClientRect().top - 10);
          const far=document.querySelector('tr[data-tip="wait:steady-wait-0"]');
          far.focus({preventScroll:true});
          const bounds=far.getBoundingClientRect();
          const first=[...document.querySelectorAll('.wrow[data-tip]')].find(row=>{const r=row.getBoundingClientRect();return r.top>=0&&r.bottom>0&&r.top<innerHeight;});
          return {farInView:bounds.bottom>0&&bounds.top<innerHeight, key:first.dataset.tip, top:first.getBoundingClientRect().top};
        })()`);
        assert.ok(!outOfView.farInView && outOfView.key==='wait:steady-wait-6', 'The setup is wrong: '+JSON.stringify(outOfView));
        servedReading = changedSteady;
        const outOfViewTop = await evaluate(`(async () => {
          await pageRefresh.refresh(true);
          await new Promise(resolve=>requestAnimationFrame(()=>requestAnimationFrame(resolve)));
          return document.querySelector('.wrow[data-tip="${outOfView.key}"]').getBoundingClientRect().top;
        })()`);
        assert.ok(Math.abs(outOfViewTop-outOfView.top)<1, 'A focused row out of view moves the rows in view: '+JSON.stringify({outOfView,outOfViewTop}));
        servedReading = base;
        await navigate('memory_live.html');
        for (const width of [600, 800, 1200, 1600]) {
          await call('Emulation.setDeviceMetricsOverride', {width,height:1200,deviceScaleFactor:1,mobile:false});
          await show(readings.step_unknown);
          const text = await evaluate("document.querySelector('#walk').textContent");
          assert.ok(!text.includes('owner not recorded'), `The walk shows an unknown owner at ${width} px.`);
        }
        // A reload of the same page keeps its scroll; the pixel checks below read the page from its top.
        await evaluate('scrollTo(0,0)');
        for (const theme of themes) {
          await call('Emulation.setEmulatedMedia', {features:[{name:'prefers-color-scheme',value:theme}]});
          for (const width of widths) {
            await call('Emulation.setDeviceMetricsOverride', {width,height:1200,deviceScaleFactor:1,mobile:false});
            await show(readings.aws_costs);
            await checkAwsCosts(evaluate, theme === 'dark' && width === 1400);
            await show(base);
            await evaluate(`renderAwsCosts(undefined)`);
            assert.equal(await evaluate(`document.querySelector('#aws-cost-content').textContent`), 'no record');
            // A render keeps the viewed row in place, so the scroll of the last width stays; the pixel checks read from the top.
            await evaluate('scrollTo(0,0)');
            const timeCells = await evaluate(`({
              short:ago(latest.read_at-15,latest.read_at),
              waiting:[...document.querySelectorAll('tr[data-tip^="wait:"] .duration')].map(cell=>cell.textContent)
            })`);
            assert.equal(timeCells.short,'15s');
            assert.ok(timeCells.waiting.length>0);
            assert.ok(timeCells.waiting.every(text=>!text.startsWith('waits ')));
            const proof = await evaluate(`(() => {
              const rect = element => {
                const r = element.getBoundingClientRect();
                return {left:r.left, right:r.right, top:r.top, bottom:r.bottom, width:r.width, height:r.height};
              };
              const text = selector => document.querySelector(selector).textContent;
              const legend = document.querySelector('.legend-box');
              legend.open = true;
              fitLabels();
              const row = document.querySelector('.wrow[data-run]');
              const progress = row.querySelector('.row-progress');
              const cap = document.querySelector('.walk-bud');
              const table = document.querySelector('.walk-table');
              const color = name => {
                const probe = document.createElement('span');
                probe.style.backgroundColor = 'var('+name+')'; document.body.append(probe);
                const result = getComputedStyle(probe).backgroundColor; probe.remove(); return result;
              };
              const luminance = rgb => {
                const values = rgb.match(/[0-9.]+/g).slice(0,3).map(Number).map(v => {
                  const s=v/255; return s<=0.04045?s/12.92:((s+0.055)/1.055)**2.4;
                });
                return values[0]*0.2126+values[1]*0.7152+values[2]*0.0722;
              };
              const contrast = (a,b) => (Math.max(luminance(a),luminance(b))+0.05)/(Math.min(luminance(a),luminance(b))+0.05);
              // The swap rows and gauges have a layout only while their dialog is open.
              document.querySelector('[data-page-action="builds-swap"]').click();
              const swap = [...document.querySelectorAll('#swaprows .row')];
              const small = swap.find(row => row.classList.contains('owner'))?.querySelector('small');
              // A long detail wraps at phone width, so compare the first text lines, not the boxes.
              const firstLine = element => { const range=document.createRange(); range.selectNodeContents(element); return range.getClientRects()[0]; };
              const gauges = ['some','full'].map(key => {
                const value=document.querySelector('#gv-'+key), limit=document.querySelector('#limit-'+key);
                return {value:rect(value), limit:rect(limit), text:value.textContent, nowrap:getComputedStyle(value).whiteSpace};
              });
              const lower = [...document.querySelectorAll('#ticks span')].filter(e => !e.hidden).map(e=>Number(e.textContent));
              const owner = row.querySelector('.owner');
              const card = document.querySelector('#walk').closest('.card');
              const metrics = {
                headings:[...table.querySelectorAll('thead th:not(.row-action, .kill)')].map(${headerName}),
                slotCells:table.querySelectorAll('.slot').length,
                answer:text('#answer'),
                queueHeaders:[...table.querySelectorAll('tbody tr.queue-head th:not(.row-action, .kill)')].map(${headerName}),
                queueHeaderHeight:table.querySelector('tr.queue-head')?.getBoundingClientRect().height,
                queueSpacerHeight:document.querySelector('.walk-chart .queue-head')?.getBoundingClientRect().height,
                stages:[...table.querySelectorAll('tbody tr[data-tip^="row:"] .place')].map(e=>e.textContent),
                layout:document.querySelector('#walk').classList.contains('beside')?'beside':'stacked',
                rowOffsets:[...table.querySelectorAll('tbody tr[data-tip]')].map(metadata=>{
                  const chart=document.querySelector('.wrow[data-tip="'+metadata.dataset.tip+'"]');
                  return {chart:rect(chart).top-rect(document.querySelector('.walk-chart-head')).bottom,
                    table:rect(metadata).top-rect(table.querySelector('thead tr')).bottom};
                }),
                roomRow:!!(table.querySelector('tr.room') || document.querySelector('.wrow.room')),
                freeTitle:document.querySelector('.walk-chart .queue-head .free-amount')?.textContent ?? null,
                machine:table.querySelector('td.machine')?.textContent,
                capValue:!!document.querySelector('#cap-value'), capBrace:text('#bv-cap'), legendCap:text('#v-cap'), room:text('#v-room'),
                roomBar:rect(document.querySelector('#s-room')), roomColor:color('--room'),
                rowLeft:rect(row.querySelector('.row-label')).left,
                headingLeft:rect(card.querySelector('.section-head')).left,
                reservedAmount:getComputedStyle(row.querySelector('.reserved-amount')).color,
                dimColor:color('--ink-2'),
                leftover:text('#leftover-rows'), history:text('#builds-costs-dialog'), top:text('#report-top'),
                costWindow:text('#cost-window'), pressureReason:text('#pressure-reason'),
                charts:document.querySelectorAll('#history-charts svg').length,
                progress:progress?rect(progress):null, capLine:rect(cap),
                progressColor:progress?getComputedStyle(progress).backgroundColor:null,
                reservedColors:[color('--res-a'),color('--res-b')],
                reservedRatios:['--res-a','--res-b'].map(name=>contrast(color(name),color('--card'))),
                swapRows:swap.length, swapText:swap.map(e=>e.textContent),
                swapBytes:swap.filter(e=>e.dataset.bytes).map(e=>Number(e.dataset.bytes)),
                swapContrast:small?contrast(getComputedStyle(small).color,color('--card')):null,
                swapBaseline:small?firstLine(small).bottom-firstLine(small.parentElement.querySelector('.name')).bottom:0,
                gauges, lower,
                name:row.querySelector('.name').textContent, owner:owner?.textContent||'',
                walk:rect(document.querySelector('#walk')), card:rect(card),
                amountHeader:document.querySelector('.walk-amount-head')?.textContent||document.querySelector('#walk').textContent,
                swapBars:document.querySelectorAll('#builds-swap-dialog .gt').length,
                legacySwapBar:!!document.querySelector('#builds-swap-dialog .swapbar'),
              };
              document.querySelector('#builds-swap-dialog [data-close]').click();
              return metrics;
            })()`);
            assert.deepEqual(proof.headings, runningHeaders);
            assert.equal(proof.slotCells,0,'The step table has no Slot column.');
            assert.equal(proof.answer,'Free for the next step');
            assert.deepEqual(proof.queueHeaders, queuedHeaders);
            assert.equal(proof.queueHeaderHeight,proof.queueSpacerHeight);
            assert.ok(proof.stages.includes('testing'));
            assert.ok(proof.stages.every(stage => ['building','testing','—'].includes(stage)));
            // The table never moves under the chart; a narrow pane scrolls the step chart sideways.
            assert.equal(proof.layout,'beside','The table moved under the chart at '+width+' px.');
            for(const offsets of proof.rowOffsets)
              assert.ok(Math.abs(offsets.chart-offsets.table)<=1,'The chart and table rows differ. '+JSON.stringify({theme,width,offsets,all:proof.rowOffsets}));
            await assertRowCenters(evaluate);
            // nate, L1092: the free room shows in the Waiting title row, so no room row is left.
            assert.equal(proof.roomRow,false,'A room row is still shown.');
            assert.match(proof.freeTitle ?? '',/^Free .*GiB$/);
            assert.equal(proof.machine, 'fixture');
            assert.match(proof.room, /GiB/);
            for (const age of ['45m','19h','2d']) assert.ok(proof.leftover.includes(age), age);
            assert.match(proof.leftover,/pid 46/);
            assert.ok(!/pid (70|80)\b/.test(proof.leftover), 'The leftover list includes a live build or compiler service.');
            assert.ok(!proof.history.includes('Build history'));
            assert.match(proof.costWindow,/^Last 3 days: Nov 4, 2026 – Nov 7, 2026 · America\/New_York/);
            assert.equal(proof.pressureReason,'Pressure is unreadable: /private/proc/pressure/memory');
            assert.equal(proof.charts, 0, 'The removed history chart remains.');
            assert.match(proof.top, /Memory wait/);
            assert.match(proof.top, /Memory wait on fixture: /);
            assert.match(proof.top, /fixture nextest paid 75% of it\./);
            assert.match(proof.top, /Action: lower the memory peak of fixture nextest\./);
            assert.ok(proof.progress && proof.progress.width > 0, 'The progress line is absent.');
            assert.ok(proof.progress.height <= 3, 'The progress line is too thick.');
            assert.ok(proof.progress.right <= proof.capLine.left + 1, 'The progress line crosses the cap.');
            assert.equal(proof.swapRows, base.swap_rows + 6);
            assert.match(proof.swapText[0], /Outside builds and CI/);
            assert.match(proof.swapText[base.swap_rows+1], /25 smaller groups/);
            assert.match(proof.swapText[base.swap_rows+1], /5\.1 GiB/);
            assert.match(proof.swapText.at(-3), /Not attributed7\.0 B/);
            assert.match(proof.swapText.at(-2), /Builds and CI/);
            assert.match(proof.swapText.at(-1), /All swap used7\.8 GiB/);
            assert.equal(proof.swapBytes.slice(0,-1).reduce((sum,bytes)=>sum+bytes,0),proof.swapBytes.at(-1));
            assert.equal(proof.swapBytes.at(-1),base.swap.used_bytes);
            // The user, 11-30 (List 891): the Memory table shows the cap once, on the cap brace under the bar.
            assert.equal(proof.capValue,false,'The Memory head still shows the cap.');
            assert.equal(proof.capBrace+' GiB',proof.legendCap);
            assert.ok(!proof.legacySwapBar, 'The page repeats the swap bar.');
            assert.equal(proof.swapBars, 3);
            for (const ratio of proof.reservedRatios) assert.ok(ratio >= 3, 'The reservation contrast is below 3:1.');
            assert.ok(proof.swapContrast >= 4.5, 'The swap text contrast is below 4.5:1.');
            assert.ok(Math.abs(proof.swapBaseline) <= 1, 'The swap labels use different baselines.');
            assert.ok(proof.lower.every(value => value < base.cap), 'The lower axis reaches the cap.');
            assert.ok(Math.abs(proof.rowLeft-proof.headingLeft)<=1, 'The rows miss the card text edge.');
            assert.equal(proof.reservedAmount,proof.dimColor);
            assert.ok(!proof.owner.includes('handler'), 'The page repeats the unit beside the name.');
            assert.ok(proof.amountHeader.includes('Used · reserved'), 'The memory amounts have no header.');
            for (const gauge of proof.gauges) assert.equal(gauge.nowrap, 'nowrap');
            const checkPixel = async (x,y,color,label) => {
              const expected = color.match(/[0-9.]+/g).slice(0,3).map(Number);
              const actual = await readPixel(x,y);
              assert.ok(actual.every((value,index)=>Math.abs(value-expected[index])<=1),
                label+' '+JSON.stringify({x,y,actual,expected}));
            };
            await checkPixel(proof.progress.left+proof.progress.width/2,
              (proof.progress.top+proof.progress.bottom)/2,proof.progressColor,'The progress pixels differ.');
            // Read the room bar above its label.
            await checkPixel(proof.roomBar.left+5,proof.roomBar.top+4,proof.roomColor,
              'The room pixels differ at '+theme+' '+width+' px.');
            if (comparisonImages) proofs.push({theme,width,metrics:proof});
            // The user, 11-22: each section opens from its heading button in a dialog; Escape closes it and returns focus.
            for (const action of ['builds-swap','builds-costs','builds-leftovers']) {
              const button=await evaluate(`(() => {
                const box=document.querySelector('[data-page-action="${action}"]').getBoundingClientRect();
                return {x:box.left+box.width/2,y:box.top+box.height/2};
              })()`);
              await call('Input.dispatchMouseEvent',{type:'mousePressed',...button,button:'left',buttons:1,clickCount:1});
              await call('Input.dispatchMouseEvent',{type:'mouseReleased',...button,button:'left',buttons:0,clickCount:1});
              const opened=await evaluate(`(() => {
                const dialog=document.querySelector('#${action}-dialog');
                return {modal:dialog.matches(':modal'),right:dialog.getBoundingClientRect().right,
                  captureWindows:pageCaptureWindows().map(window=>window.id)};
              })()`);
              assert.ok(opened.modal, action+' does not open its dialog.');
              assert.deepEqual(opened.captureWindows, [action + '-dialog']);
              assert.ok(opened.right<=width, action+' leaves the window at '+width+' px.');
              if (action==='builds-swap') {
                // Closed, the page does not place the limit labels; the ResizeObserver places them when the dialog opens.
                const limits=await evaluate(`(async () => {
                  await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
                  const lefts=() => ['some','full'].map(key => document.querySelector('#limit-'+key).style.left);
                  const observed=lefts();
                  placeLimitLabels();
                  return {observed,placed:lefts()};
                })()`);
                assert.deepEqual(limits.observed,limits.placed,'The swap dialog opens with its limit labels out of place.');
                assert.ok(limits.placed.every(left => left!==''),'The swap dialog opens with no limit label place.');
              }
              for (const type of ['keyDown','keyUp'])
                await call('Input.dispatchKeyEvent',{type,key:'Escape',code:'Escape',windowsVirtualKeyCode:27});
              // The dialog close event returns focus after the close, so read it one frame later.
              const closed=await evaluate(`(async () => {
                await new Promise(resolve => requestAnimationFrame(resolve));
                return {open:document.querySelector('#${action}-dialog').open,focus:document.activeElement.dataset.pageAction};
              })()`);
              assert.deepEqual(closed,{open:false,focus:action},action+' does not close or return focus.');
            }
            // The pressure pill opens Swap without its tooltip. Escape returns focus to the pill.
            for (const input of ['mouse', 'keyboard', 'touch']) {
              if (input === 'touch') await call('Emulation.setTouchEmulationEnabled', {enabled:true});
              const pill=await evaluate(`(() => {
                hideTip();
                const button = document.querySelector('#pill');
                button.focus({preventScroll:true});
                const box = button.getBoundingClientRect();
                return {x:box.left+box.width/2,y:box.top+box.height/2};
              })()`);
              if (input === 'mouse') {
                await call('Input.dispatchMouseEvent',{type:'mouseMoved',...pill});
                await call('Input.dispatchMouseEvent',{type:'mousePressed',...pill,button:'left',buttons:1,clickCount:1});
                await call('Input.dispatchMouseEvent',{type:'mouseReleased',...pill,button:'left',buttons:0,clickCount:1});
              } else if (input === 'keyboard') {
                await pressSpace();
              } else {
                await call('Input.dispatchTouchEvent',{type:'touchStart',touchPoints:[pill]});
                await call('Input.dispatchTouchEvent',{type:'touchEnd',touchPoints:[]});
              }
              const pillOpened = await evaluate(`({open:document.querySelector('#builds-swap-dialog').open,
                tip:document.querySelector('#tip').classList.contains('on')})`);
              assert.deepEqual(pillOpened,{open:true,tip:false},'Swap or its tooltip is wrong for '+input+'.');
              for (const type of ['keyDown','keyUp'])
                await call('Input.dispatchKeyEvent',{type,key:'Escape',code:'Escape',windowsVirtualKeyCode:27});
              const pillClosed=await evaluate(`(async () => {
                await new Promise(resolve => requestAnimationFrame(resolve));
                return {open:document.querySelector('#builds-swap-dialog').open,focus:document.activeElement.id};
              })()`);
              assert.deepEqual(pillClosed,{open:false,focus:'pill'},'The swap dialog does not return focus to the pressure pill.');
              if (input === 'touch') await call('Emulation.setTouchEmulationEnabled', {enabled:false});
            }
            // A queue outage closes an open section dialog and hides the section buttons with the cards.
            const outage=await evaluate(`(async () => {
              document.querySelector('[data-page-action="builds-swap"]').click();
              showQueueError('The queue did not answer.');
              await new Promise(resolve => requestAnimationFrame(resolve));
              const shown=[...document.querySelectorAll('[data-page-action^="builds-"]')].filter(button=>button.getClientRects().length).length;
              const open=document.querySelectorAll('dialog[id^="builds-"][open]').length;
              document.body.classList.remove('queue-unavailable');
              return {shown,open};
            })()`);
            assert.deepEqual(outage,{shown:0,open:0},'A queue outage leaves a section button or dialog on the page.');
            const tokenReview=structuredClone(base);
            tokenReview.read_at += 1;
            const running=tokenReview.walk.find(row=>row.queued&&!row.ci);
            tokenReview.walk=[
              {...running,name:'hana nextest',unit:'queue',machine:'claude-aws',tokens:6,
                machine_name:'c7a.4xlarge',aws_region:'eu-south-2',started_at:tokenReview.read_at-3600,
                launch:{launch_id:'eu-south-2:i-original',elapsed_seconds:1800},
                spot_price:{usd_per_hour:'0.60',source:'saved Spot price',zone:'eu-south-2b'},
                download:{size_bytes:10415295693,usd:'0.20830591386'}},
              {...running,name:'tools nextest',unit:'tests',machine:'natedev',machine_name:'natedev',pid:51},
            ];
            tokenReview.tokens={kind:'TokenPool',total:31,free:4,memory_floor_bytes:12*2**30,paused:false};
            tokenReview.token_counts='';
            tokenReview.waiters=[];
            tokenReview.ram.build_tools_bytes=0;
            tokenReview.walk[0].key='cost-aws';
            tokenReview.walk[1].key='cost-local';
            tokenReview.fresh_until=tokenReview.read_at;
            const runColumns=await evaluate(`(async()=>{
              await reportRequest;
              const original=${JSON.stringify(tokenReview)};
              const waiter=${JSON.stringify(base.waiters[0])};
              const dateNow=Date.now, fetchBefore=window.fetch, renderBefore=window.render;
              const reportBefore=window.renderReport;
              const setIntervalBefore=window.setInterval, accessBefore=queueAccess;
              const start=performance.now();
              const status=document.querySelector('[data-page-status]');
              const ageLimit=JSON.parse(status.dataset.statusOptions).ageLimit;
              const costCell=(key='cost-aws')=>document.querySelector('td[data-cost-row="'+key+'"]');
              const costRowKey=()=>costCell().closest('tr').dataset.tip;
              const pair=key=>[costCell(key).previousElementSibling.textContent,costCell(key).textContent];
              const value=(key,label)=>{
                showTip(key,700,420);
                const cell=[...document.querySelectorAll('#tip dt')].find(cell=>cell.textContent===label);
                return cell?.nextElementSibling.textContent;
              };
              const moveClock=seconds=>{performance.now=()=>start+seconds*1000;};
              const nextCost=cell=>new Promise((resolve,reject)=>{
                const observer=new MutationObserver(()=>{
                  observer.disconnect();
                  clearTimeout(deadline);
                  resolve(cell.textContent);
                });
                const deadline=setTimeout(()=>{
                  observer.disconnect();
                  reject(new Error('The page timer left Cost at ' + cell.textContent + '.'));
                },Math.max(1000,SECONDS*3000));
                observer.observe(cell,{childList:true,subtree:true,characterData:true});
              });
              const cases={};
              const regions={};
              const result=(name,key)=>{
                cases[name]=[status.dataset.state,...pair(key)];
                regions[name]=costCell(key).parentElement.querySelector('.machine-region').textContent;
              };
              const afterCostTick=(name,key)=>{
                refreshRunningCosts();
                result(name,key);
              };
              let response=original, httpStatus=200, blockedResponse, feedReads=0;
              let reportReads=0, reportDraws=0;
              const reportReply=Promise.withResolvers();
              const reportAction='Report response after several queue refreshes.';
              const read=async reading=>{
                response=reading;
                await pageRefresh.refresh(true);
              };
              const updateRow=(reading,fields)=>({
                ...reading,walk:[{...reading.walk[0],...fields},...reading.walk.slice(1)]
              });
              const priced=(reading,rate)=>updateRow(reading,{spot_price:{...reading.walk[0].spot_price,usd_per_hour:rate}});
              try {
                window.render=window.renderReading;
                window.renderReport=report=>{
                  if(report?.top?.[0]?.action===reportAction) reportDraws++;
                  reportBefore(report);
                };
                window.fetch=(url,...args)=>{
                  if(url==='report.json?v=cost-report') {
                    reportReads++;
                    return reportReply.promise;
                  }
                  if(url!=='memory.json') return fetchBefore(url,...args);
                  feedReads++;
                  if(blockedResponse) return blockedResponse;
                  return Promise.resolve(new Response(JSON.stringify(response),{status:httpStatus}));
                };
                moveClock(0);
                window.setInterval=window.proofSetInterval;
                const reportReading={...original,report_version:'cost-report'};
                let deadline;
                try {
                  await Promise.race([read(reportReading),new Promise((_,reject)=>{
                    deadline=setTimeout(()=>reject(new Error('The held report blocked the queue.')),2000);
                  })]);
                } finally {
                  clearTimeout(deadline);
                }
                result('queue draws while the report waits');
                const queueCommitAges=[];
                for(let age=1;age<=3;age++) {
                  await read({...reportReading,read_at:reportReading.read_at+age});
                  queueCommitAges.push(latest.read_at-reportReading.read_at);
                }
                const reportData=structuredClone(original.report);
                reportData.top[0].action=reportAction;
                reportReply.resolve(new Response(JSON.stringify(reportData)));
                await reportRequest;
                await read(reportReading);
                result('report arrives after several queue reads');
                const reportResult={reads:reportReads,draws:reportDraws,queueCommitAges,
                  shown:document.querySelector('#top-costs').textContent.includes(reportAction)};
                window.setInterval=setIntervalBefore;
                const table=document.querySelector('.walk-table');
                const rows=[...table.querySelectorAll('tr[data-tip^="row:"]')];
                const iconHeader=table.querySelector('thead th.machine');
                const cost=costCell();
                const tokens=rows.map(row=>value(row.dataset.tip,'Tokens'));
                cost.dispatchEvent(new PointerEvent('pointermove',{
                  bubbles:true,pointerType:'mouse',clientX:700,clientY:420,
                }));
                const costFields=[...document.querySelectorAll('#tip.on dt')].map(cell=>
                  [cell.textContent,cell.nextElementSibling.textContent]);
                const regionIndex=costFields.findIndex(([label])=>label==='AWS region');
                const costHover={ownTip:cost.hasAttribute('data-tip'),key:tips.key(),
                  awsFields:costFields.slice(regionIndex,regionIndex+3),
                  priceLines:costFields.filter(([label])=>label==='Spot price').length};
                const columns={tokens,costHover,reportResult,
                  headers:[iconHeader.querySelector('svg')!==null,
                    ...[...iconHeader.parentElement.children].slice(5,8).map(cell=>cell.textContent)],
                  tokenColumns:table.querySelectorAll('th.tokens,td.tokens').length,
                  machine:rows[0].querySelector('.machine-label').textContent,
                  localCost:costCell('cost-local').textContent,
                  pool:[...document.querySelectorAll('#walk-tokens dt')].map(label=>[label.textContent,label.nextElementSibling.textContent]),
                  poolAlignment:[...document.querySelectorAll('#walk-tokens dd')].map(value=>getComputedStyle(value).textAlign),
                  lastColumns:rows.map(row=>[...row.children].slice(-4).map(cell=>cell.className))};
                hideTip();
                const initial=cost.textContent;
                const readsBeforeTicks=feedReads;
                moveClock(60);
                const afterTick=await nextCost(cost);
                Date.now=()=>dateNow()-3600000;
                moveClock(120);
                const afterClockChange=await nextCost(cost);
                const tickFeedReads=feedReads-readsBeforeTicks;
                Date.now=dateNow;

                const delayed={...original,read_at:original.read_at+1,fresh_until:original.fresh_until+1};
                await read(delayed);
                result('delayed Live sample');
                const lower=priced(delayed,'0.30');
                await read(lower);
                result('Live rate decrease');

                moveClock(180);
                await read(updateRow(lower,{spot_price:undefined}));
                result('Live price missing');
                moveClock(240);
                await read(lower);
                result('Live price returns');

                Date.now=()=>(lower.fresh_until+ageLimit+2)*1000;
                await read(priced(lower,'1.20'));
                result('Late rate change');
                const lateRate=value(costRowKey(),'Spot price');
                hideTip();
                const replacement=updateRow(lower,{machine_name:'c7a.8xlarge',aws_region:'eu-west-1',
                  spot_price:{...lower.walk[0].spot_price,usd_per_hour:'0.60',zone:'eu-west-1b'},
                  launch:{launch_id:'replacement',elapsed_seconds:1200}});
                await read(updateRow(replacement,{spot_price:undefined}));
                result('Late replacement without a price');
                await read(replacement);
                result('Late replacement');
                columns.lateReplacementAws=['AWS region','Spot price'].map(label=>value(costRowKey(),label));
                hideTip();
                const first={...replacement.walk[0],key:'cost-first-late',pid:52,machine_name:'c7a.2xlarge',
                  launch:{...replacement.walk[0].launch,launch_id:'first-late'}};
                const firstSeen={...replacement,walk:[...replacement.walk,first]};
                await read(firstSeen);
                moveClock(300);
                afterCostTick('first row while Late','cost-first-late');
                const firstLateMissing={...first,key:'cost-first-late-missing',
                  launch:{launch_id:'first-late-missing'}};
                await read({...firstSeen,walk:[...firstSeen.walk,firstLateMissing]});
                result('first untimed row while Late','cost-first-late-missing');

                Date.now=dateNow;
                await read(firstSeen);
                result('Live replacement at the same read_at');
                result('first Late launch returns to Live','cost-first-late');
                await read(updateRow(replacement,{launch:{launch_id:'replacement'}}));
                result('Live row without elapsed time');
                const untimed=value(costRowKey(),'Spot price');
                hideTip();
                await read(replacement);
                moveClock(360);
                afterCostTick('Live replacement tick');

                const retained=updateRow(priced(replacement,'2.40'),{machine_name:'c7a.16xlarge',
                  launch:{launch_id:'retained',elapsed_seconds:3600}});
                await read({...retained,read_error:'fixture'});
                moveClock(420);
                afterCostTick('retained response with an error');
                httpStatus=503;
                await read(replacement);
                result('HTTP failure');
                httpStatus=200;
                await read(replacement);
                result('return to Live at the same read_at');
                moveClock(480);
                afterCostTick('tick after return to Live');

                let release;
                blockedResponse=new Promise(resolve=>{release=resolve;});
                const refreshing=pageRefresh.refresh(true);
                await new Promise((resolve,reject)=>{
                  const observer=new MutationObserver(()=>{
                    if(status.dataset.state!=='Reading') return;
                    observer.disconnect();
                    clearTimeout(deadline);
                    resolve();
                  });
                  const limit=JSON.parse(status.dataset.statusOptions).readingDelay;
                  const deadline=setTimeout(()=>{
                    observer.disconnect();
                    reject(new Error('The delayed response did not show Reading.'));
                  },limit*1000+1000);
                  observer.observe(status,{attributes:true,attributeFilter:['data-state']});
                });
                moveClock(540);
                window.renderReading(latest);
                afterCostTick('Reading');
                blockedResponse=null;
                release(new Response(JSON.stringify(replacement)));
                await refreshing;
                setPaused(true);
                moveClock(600);
                window.renderReading(latest);
                afterCostTick('Paused');
                setPaused(false);
                await read(replacement);

                const members=['cost-wait-a','cost-wait-b'].map(row_id=>({row_id}));
                const move={...replacement,move_revision:'cost-move',
                  move_line:{revision:'cost-move',members,kept_runs:[]},
                  waiters:members.map((member,index)=>({...waiter,key:member.row_id,pid:80+index,move:member}))};
                queueAccess={token:'cost-move'};
                await read(move);
                if(!beginQueueDrag(members[1].row_id,null)) throw new Error('The Cost move did not start.');
                try {
                  await read(updateRow(priced(move,'1.20'),{machine_name:'c7a.12xlarge',aws_region:'us-east-2',
                    launch:{launch_id:'move-replacement',elapsed_seconds:900}}));
                  result('Live replacement during a move');
                  previewQueueMove(queueDrag.items[0]);
                  result('old queue preview');
                  const previewRate=value(costRowKey(),'Spot price');
                  hideTip();
                  moveClock(660);
                  afterCostTick('tick after the old queue preview');
                  await read({...retained,read_error:'fixture'});
                  moveClock(720);
                  previewQueueMove(queueDrag.items[1]);
                  afterCostTick('retained response during a move');
                  columns.previewRate=previewRate;
                  await read({...move,walk:move.walk.slice(1)});
                  result('finished run during a move');
                  previewQueueMove(queueDrag.items[0]);
                  moveClock(780);
                  afterCostTick('finished run after a preview redraw');
                } finally {
                  finishQueueDrag(false);
                }
                columns.finishedRunCleared=costCell()===null && !runningRows.displays.has('cost-aws')
                  && !runningRows.origins.has('cost-aws');
                delete performance.now;
                const precisionRow={...priced(original,'0.323').walk[0],key:'cost-precision',pid:53,
                  name:'hana check',started_at:original.read_at-360,
                  launch:{launch_id:'precision',elapsed_seconds:360}};
                const roundingSeconds=119*60;
                const roundingRow={...priced(original,'0.03').walk[0],key:'cost-rounding',pid:54,
                  started_at:original.read_at-roundingSeconds,
                  launch:{launch_id:'rounding',elapsed_seconds:roundingSeconds}};
                await read({...original,walk:[...original.walk,precisionRow,roundingRow]});
                result('cost rounds to three decimals','cost-precision');
                result('cost rounds up at the midpoint','cost-rounding');
                const box=${comparisonImages} ? document.querySelector('.walk-table').getBoundingClientRect() : null;
                return {...columns,cases,regions,initial,afterTick,afterClockChange,feedReads:tickFeedReads,lateRate,untimed,
                  clip:box ? {x:Math.floor(box.left)-4,y:Math.floor(box.top+scrollY)-4,
                    width:Math.ceil(box.width)+8,height:Math.ceil(box.height)+8,scale:1} : undefined};
              } finally {
                reportReply.resolve(new Response(null,{status:503}));
                Date.now=dateNow;
                delete performance.now;
                window.fetch=fetchBefore;
                window.render=renderBefore;
                window.renderReport=reportBefore;
                window.setInterval=setIntervalBefore;
                queueAccess=accessBefore;
              }
            })()`);
            assert.deepEqual(runColumns.headers,[true,'Region','Machine','Cost']);
            assert.equal(runColumns.tokenColumns,0);
            assert.deepEqual(runColumns.tokens,['6','—']);
            assert.deepEqual(runColumns.costHover,{ownTip:false,key:'row:cost-aws',
              awsFields:[['AWS region','eu-south-2'],['Spot price','$0.60 / hr'],['Download','9.7 GiB · $0.21']],priceLines:1});
            assert.deepEqual(runColumns.reportResult,{reads:1,draws:1,queueCommitAges:[1,2,3],shown:true});
            assert.deepEqual([runColumns.initial,runColumns.afterTick,runColumns.afterClockChange],['$0.300','$0.310','$0.320']);
            assert.equal(runColumns.feedReads,0);
            for (const [name,state,machine,cost] of [
              ['queue draws while the report waits','Live','c7a.4xlarge','$0.300'],
              ['report arrives after several queue reads','Live','c7a.4xlarge','$0.300'],
              ['delayed Live sample','Live','c7a.4xlarge','$0.320'],
              ['Live rate decrease','Live','c7a.4xlarge','$0.160'],
              ['Live price missing','Live','c7a.4xlarge','—'],
              ['Live price returns','Live','c7a.4xlarge','$0.170'],
              ['Late rate change','Late','c7a.4xlarge','$0.170'],
              ['Late replacement without a price','Late','c7a.4xlarge','$0.170'],
              ['Late replacement','Late','c7a.4xlarge','$0.170'],
              ['first row while Late','Late','c7a.2xlarge','$0.200'],
              ['first untimed row while Late','Late','c7a.2xlarge','—'],
              ['Live replacement at the same read_at','Live','c7a.8xlarge','$0.210'],
              ['first Late launch returns to Live','Live','c7a.2xlarge','$0.210'],
              ['Live row without elapsed time','Live','c7a.8xlarge','—'],
              ['Live replacement tick','Live','c7a.8xlarge','$0.220'],
              ['retained response with an error','Failed','c7a.8xlarge','$0.220'],
              ['HTTP failure','Failed','c7a.8xlarge','$0.220'],
              ['return to Live at the same read_at','Live','c7a.8xlarge','$0.230'],
              ['tick after return to Live','Live','c7a.8xlarge','$0.240'],
              ['Reading','Reading','c7a.8xlarge','$0.240'],
              ['Paused','Paused','c7a.8xlarge','$0.250'],
              ['Live replacement during a move','Live','c7a.12xlarge','$0.300'],
              ['old queue preview','Live','c7a.12xlarge','$0.300'],
              ['tick after the old queue preview','Live','c7a.12xlarge','$0.320'],
              ['retained response during a move','Failed','c7a.12xlarge','$0.320'],
              ['finished run during a move','Live','c7a.12xlarge','$0.320'],
              ['finished run after a preview redraw','Live','c7a.12xlarge','$0.320'],
              ['cost rounds to three decimals','Live','c7a.4xlarge','$0.032'],
              ['cost rounds up at the midpoint','Live','c7a.4xlarge','$0.060'],
            ]) assert.deepEqual(runColumns.cases[name],[state,machine,cost],name);
            for (const [name,region] of [
              ['Late replacement without a price','eu-south-2'],
              ['Late replacement','eu-south-2'],
              ['first row while Late','eu-west-1'],
              ['Live replacement at the same read_at','eu-west-1'],
              ['Live replacement during a move','us-east-2'],
              ['old queue preview','us-east-2'],
              ['finished run after a preview redraw','us-east-2'],
            ]) assert.equal(runColumns.regions[name],region,name);
            assert.equal(runColumns.lateRate,'$0.30 / hr');
            assert.deepEqual(runColumns.lateReplacementAws,['eu-south-2','$0.30 / hr']);
            assert.equal(runColumns.untimed,'$0.60 / hr');
            assert.equal(runColumns.previewRate,'$1.20 / hr');
            assert.equal(runColumns.finishedRunCleared,true);
            assert.equal(runColumns.machine,'c7a.4xlarge');
            assert.equal(runColumns.localCost,'—');
            assert.deepEqual(runColumns.lastColumns,
              [['vcpus','cpu','row-action','kill'],['vcpus','cpu','row-action','kill']]);
            assert.deepEqual(runColumns.pool,[['Total','31'],['Available','4']]);
            assert.deepEqual(runColumns.poolAlignment,['right','right']);
            if(comparisonImages&&theme==='dark'&&width===1400) {
              await saveScreenshot('running-columns-dark-desktop',{captureBeyondViewport:true,clip:runColumns.clip});
            }
            for(const state of ['active','paused','unavailable']) {
              const tokenReading=structuredClone(tokenReview);
              if(state==='paused') {
                tokenReading.tokens.free=0;
                tokenReading.tokens.paused=true;
                tokenReading.token_counts='steve cannot be asked.';
              }
              if(state==='unavailable') tokenReading.tokens={kind:'TokenPoolUnavailable',reason:'steve exited 1.'};
              await show(tokenReading);
              const tokenView=await evaluate(`(() => {
                showTip('tokens',200,200);
                const tip=document.querySelector('#tip');
                const box=tip.getBoundingClientRect();
                return {rows:tooltipRows('tokens',latest),grids:tip.querySelectorAll('dl.tip').length,
                  values:[...tip.querySelectorAll('dt + dd')].map(value=>getComputedStyle(value).textAlign),
                  clipped:box.left<0||box.right>innerWidth||box.top<0||box.bottom>innerHeight};
              })()`);
              const fields=Object.fromEntries(tokenView.rows.map(row=>[row.label,row.value]));
              assert.equal(fields.Tokens,state==='unavailable'?'unavailable':'');
              assert.equal(tokenView.grids,1);
              assert.ok(tokenView.values.every(value=>value==='right'));
              assert.equal(tokenView.clipped,false);
              if(state==='unavailable') {
                assert.deepEqual(fields,{Tokens:'unavailable'});
              } else {
                assert.equal(fields.Total,'31');
                assert.equal(fields.Available,state==='paused'?'0':'4');
                assert.equal(fields['Pause below'],'12.0 GiB');
                assert.equal(fields.Pool,state);
                assert.equal(fields['Per-build counts'],state==='paused'?'unavailable':'known');
                if(state==='paused') assert.equal(fields.Because,'steve cannot be asked');
              }
              if (comparisonImages) comparisons.push({tokenTooltip:true,theme,width,state,...tokenView});
              if(comparisonImages&&theme==='dark'&&width===1400) {
                const box=await evaluate("(() => {const r=document.querySelector('#tip').getBoundingClientRect();return {x:Math.floor(r.left)-2,y:Math.floor(r.top+scrollY)-2,width:Math.ceil(r.width)+4,height:Math.ceil(r.height)+4,scale:1};})()");
                await saveScreenshot(`tokens-${state}-dark-desktop`,{captureBeyondViewport:true,clip:box});
              }
            }
            await show(base);

            proof.swapRefresh=await evaluate(`(async () => {
              const originalFetch=window.fetch, originalRender=window.render;
              const data=structuredClone(latest);
              const states=[];
              let redraws=0;
              document.querySelector('#swaprows .smaller details').open=true;
              try {
                window.render=reading=>{ window.renderReading(reading); redraws++; };
                window.fetch=async()=>({ok:true,json:async()=>structuredClone(data)});
                for(let read=1;read<=2;read++) {
                  const index=data.swap_by.findIndex(row=>row.kind==='smaller');
                  data.swap_by.splice(read,0,data.swap_by.splice(index,1)[0]);
                  await pageRefresh.refresh(true);
                  if(redraws!==read) {
                    const reason=document.querySelector('[data-status-reason]').textContent;
                    throw new Error('Swap redraw failed. ' + reason);
                  }
                  states.push(document.querySelector('#swaprows .smaller details').open);
                }
                document.querySelector('#swaprows .smaller details').open=false;
                window.renderReading(data);
                return {states,closed:!document.querySelector('#swaprows .smaller details').open};
              } finally { window.fetch=originalFetch; window.render=originalRender; }
            })()`);
            assert.deepEqual(proof.swapRefresh,{states:[true,true],closed:true},
              'The smaller-owner list loses its state across two refreshes or a row move.');

            const topBefore = await evaluate("document.querySelector('#top-costs').textContent");
            await show(base);
            assert.equal(await evaluate("document.querySelector('#top-costs').textContent"), topBefore);
            const updatedReport = structuredClone(base);
            updatedReport.report.top[0].action = 'Updated cost action.';
            await show(updatedReport);
            assert.match(await evaluate("document.querySelector('#top-costs').textContent"), /Updated cost action/);
            await show(base);

            // The Running chart keeps its layout when the RAM readings disagree.
            const disagreeReading=structuredClone(readings.cloud_region);
            disagreeReading.ram.agreement='disagree';
            const detailLayouts={};
            for(const [name,stage,location,reading] of [
              ['cloud_stage','tools ready','',readings.cloud_stage],
              ['cloud_region','tests start','eu-south-2, zone a',readings.cloud_region],
              ['cloud_region_disagree','tests start','eu-south-2, zone a',disagreeReading],
              ['cloud_zone','testing','eu-south-2, zone us-east-1b',readings.cloud_zone],
              ['cloud_empty','testing','',readings.cloud_empty]]) {
              await show(reading);
              const detailProof=await evaluate(`(() => {
                const row=[...document.querySelectorAll('.walk-table tbody tr')].find(row=>row.querySelector('td.kill')?.dataset.pid==='700001');
                const chart=document.querySelector('.wrow[data-tip="'+row.dataset.tip+'"]');
                const amounts=chart.querySelector('.amounts');
                const fields=Object.fromEntries(tooltipRows(row.dataset.tip,latest).map(({label,value})=>[label,value]));
                return {stage:row.querySelector('.place').textContent,fields,
                  text:amounts.textContent,font:getComputedStyle(amounts).fontSize,
                  ownerFont:getComputedStyle(chart.querySelector('.owner')).fontSize,
                  rootFont:getComputedStyle(document.documentElement).fontSize,
                  beside:document.querySelector('#walk').classList.contains('beside'),
                  detailWidth:amounts.getBoundingClientRect().width,
                  tableLeft:document.querySelector('.walk-table').getBoundingClientRect().left,
                  barHidden:document.querySelector('#barwrap').hidden,
                  bars:[...document.querySelectorAll('#walk .track .b')].map(bar=>{
                    const rect=bar.getBoundingClientRect();return [Math.round(rect.left),Math.round(rect.width)];}),
                  chartHeight:chart.getBoundingClientRect().height,rowHeight:row.getBoundingClientRect().height};
              })()`);
              assert.equal(detailProof.stage,stage,'The AWS Stage differs.');
              assert.equal(detailProof.text,'1 failed module · no update for 2m','The AWS detail text differs.');
              assert.equal(detailProof.fields.Memory,undefined);
              assert.equal(detailProof.fields.Where,location || undefined,'The AWS tooltip location differs.');
              const stageLabel=stage[0].toUpperCase()+stage.slice(1);
              assert.equal(detailProof.fields[stageLabel],'7 of 12 modules · 58.3%','The AWS tooltip module count differs.');
              assert.equal(detailProof.font,detailProof.ownerFont,'The AWS detail font differs from the owner font.');
              assert.equal(parseFloat(detailProof.font),parseFloat(detailProof.rootFont)*0.75);
              assert.ok(Math.abs(detailProof.chartHeight-detailProof.rowHeight)<1,'The AWS row heights differ.');
              detailLayouts[name]=detailProof;
              if(name==='cloud_region_disagree') {
                const agree=detailLayouts.cloud_region;
                assert.ok(!detailProof.barHidden && !agree.barHidden,'The disagree reading hides the memory bar.');
                for(const key of ['beside','tableLeft','detailWidth','chartHeight'])
                  assert.equal(detailProof[key],agree[key],'The disagree note changes the Running chart '+key+'.');
                assert.deepEqual(detailProof.bars,agree.bars,'The disagree note changes the Running chart bars.');
              }
              if(name.startsWith('cloud_region') && requestedShot) {
                const clip=await evaluate(`(() => {
                  const r=document.querySelector('#walk').closest('.card').getBoundingClientRect();
                  return {x:r.left+scrollX,y:r.top+scrollY,width:r.width,height:r.height,scale:1};
                })()`);
                await saveScreenshot(`${theme}-${width}-${name==='cloud_region'?'aws':'aws-disagree'}`,{captureBeyondViewport:true,clip});
              }
            }

            // nate, 12-01 (List 1086): the tooltip stage line ends with the share done.
            for(const [name,lateAge,modules,failed] of [
              ['cloud','2m','7 of 12 modules · 58.3%','1 failed module'],
              ['cloud_zero','2d 7h','123456 of 999999 modules · 12.3%','123456 failed modules']]) {
            await show(readings[name]);
            const cloudRow=readings[name].walk.find(row=>row.kind==='cloud');
            assert.equal(cloudRow.late_age,lateAge);
            assert.ok(!cloudRow.status.includes('no update for'),'The feed mixes the state and late age.');
            const cloudProof=await evaluate(`(() => {
              const table=document.querySelector('.walk-table');
              const rows=[...table.querySelectorAll('tbody tr')];
              const running=rows.find(row=>row.querySelector('td.kill')?.dataset.pid==='700001');
              const waiting=rows.find(row=>row.querySelector('td.kill')?.dataset.pid==='700002');
              const details=row=>row?document.querySelector('.wrow[data-tip="'+row.dataset.tip+'"]'):null;
              const runningDetails=details(running),waitingDetails=details(waiting);
              const cloudText=(running?.textContent || '')+' '+(runningDetails?.textContent || '');
              const stale=[...(runningDetails?.querySelectorAll('*') || [])].find(element=>
                element.childElementCount===0 && element.textContent.includes('no update for'));
              return {headings:[...table.querySelectorAll('thead th:not(.row-action, .kill)')].map(${headerName}),
                running:cloudText,waiting:(waiting?.textContent || '')+' '+(waitingDetails?.textContent || ''),
                stage:running?.querySelector('.place')?.textContent,
                moduleCount:tooltipRows(running.dataset.tip,latest).find(row=>row.label==='Testing')?.value,
                machine:running?.querySelector('td.machine .machine')?.dataset.machine,
                place:waiting?.querySelector('.place')?.textContent,
                waitingMachine:waiting?.querySelector('td.machine .machine')?.dataset.machine,
                localWaiting:(() => {const index=latest.waiters.findIndex(row=>row.kind!=='cloud');
                  return index<0?null:{shown:[...table.querySelectorAll('tr[data-tip="'+proofTip('wait',index)+'"] td.machine .machine')]
                    .map(icon=>icon.dataset.machine).join(' or '),
                    targets:(latest.waiters[index].targets||[]).join(' or ')};})(),
                beside:document.querySelector('#walk').classList.contains('beside'),
                waitingVcpus:waiting?.querySelector('.vcpus')?.textContent,
                vcpus:running?.querySelector('.vcpus')?.textContent,
                cloudCard:!!document.querySelector('#cloud'),
                statusInTable:!!running && !!waiting,
                cloudMemory:!!runningDetails?.querySelector('.reserved-amount,.used-amount,.b:not(.row-progress)'),
                progressWidth:runningDetails?.querySelector('.row-progress')?.getBoundingClientRect().width,
                progressTrackWidth:runningDetails?.querySelector('.progress-track')?.getBoundingClientRect().width,
                progressInTrack:!!runningDetails?.querySelector('.track .row-progress'),
                amounts:runningDetails?.querySelector('.amounts')?.textContent,
                trackText:runningDetails?.querySelector('.track')?.textContent,
                waitingBar:!!waitingDetails?.querySelector('.row-progress,.progress-track'),
                height:runningDetails?.getBoundingClientRect().height,
                tableHeight:running?.getBoundingClientRect().height,
                tipsMatch:runningDetails?.querySelector('.track')?.dataset.tip===running?.dataset.tip &&
                  runningDetails?.querySelector('.row-memory')?.dataset.tip===running?.dataset.tip,
                localMemory:!!document.querySelector('.wrow .track .seg-used'),
                staleColor:stale?getComputedStyle(stale).color:null,
                errorColor:(() => {const span=document.createElement('span');span.style.color='var(--cap)';
                  document.body.append(span);const color=getComputedStyle(span).color;span.remove();return color;})(),
                slots:tipText(proofTip('wait',latest.waiters.findIndex(row=>row.kind==='cloud')),latest).join(' ')};
            })()`);
            assert.deepEqual(cloudProof.headings, runningHeaders);
            assert.ok(cloudProof.statusInTable,'Cloud work is absent from the main table.');
            assert.equal(cloudProof.machine,'aws');
            assert.equal(cloudProof.vcpus,'32');
            assert.ok(!/\brunning\b/.test(cloudProof.running),'The cloud row repeats the running state.');
            assert.equal(cloudProof.stage,'testing');
            assert.equal(cloudProof.amounts,`${failed} · no update for ${lateAge}`,'The AWS detail text differs.');
            assert.equal(cloudProof.moduleCount,modules,'The AWS tooltip module count differs.');
            assert.ok(cloudProof.progressInTrack,'The cloud progress line is absent from the track.');
            assert.ok(Math.abs(cloudProof.progressWidth-cloudProof.progressTrackWidth*cloudRow.progress.percent/100)<1,
              'The cloud progress width differs from its percent.');
            assert.equal(cloudProof.trackText,'','The cloud track contains text.');
            assert.ok(!cloudProof.waitingBar,'The waiting cloud row has a progress line.');
            assert.ok(Math.abs(cloudProof.height-cloudProof.tableHeight)<1,'The cloud row heights differ.');
            assert.ok(cloudProof.tipsMatch,'The cloud hover keys differ from the local row keys.');
            assert.equal(cloudProof.place,'cloud');
            assert.equal(cloudProof.waitingMachine,'aws');
            // The user, 11-15: a queued row shows the machines that can take it in the Machine column.
            assert.ok(cloudProof.localWaiting && cloudProof.localWaiting.targets,'The fixture has no local waiting row with targets.');
            assert.equal(cloudProof.localWaiting.shown,cloudProof.localWaiting.targets);
            assert.equal(cloudProof.waitingVcpus,undefined);
            assert.match(cloudProof.waiting,/waits for a cloud slot: 1 of 1 in use/);
            assert.match(cloudProof.slots,/Runs on  AWS.*Because  natedev when AWS cannot start/s);
            assert.ok(!cloudProof.cloudCard,'The page retains a separate Cloud card.');
            assert.ok(!cloudProof.cloudMemory,'Cloud work has a memory reservation.');
            assert.ok(cloudProof.localMemory,'The local memory bar is absent.');
            assert.equal(cloudProof.staleColor,cloudProof.errorColor,'The stale age is not red.');
            if(requestedShot && theme==='light' && width===1400 && name==='cloud') {
              const clip=await evaluate(`(() => {
                const r=document.querySelector('#walk').closest('.card').getBoundingClientRect();
                return {x:r.left+scrollX,y:r.top+scrollY,width:r.width,height:r.height,scale:1};
              })()`);
              const shot=await call('Page.captureScreenshot',{format:'png',captureBeyondViewport:true,clip});
              await mkdir(dirname(requestedShot),{recursive:true});
              await writeFile(requestedShot,Buffer.from(shot.data,'base64'));
            }
            proof[name]=cloudProof;
            }
            await show(base);

            for(const [name,present] of [['mac_idle',true],['good',false]]) {
              await show(readings[name]);
              const alert=await evaluate(`(() => {
                const element=document.querySelector('#mac-idle-alert');
                const box=element.getBoundingClientRect();
                const probe=document.createElement('span');probe.style.color='var(--cap)';document.body.append(probe);
                const errorColor=getComputedStyle(probe).color;probe.remove();
                return {text:element.textContent,hidden:element.hidden,color:getComputedStyle(element).color,errorColor,
                  height:box.height,bottom:box.bottom,titleTop:document.querySelector('h1').getBoundingClientRect().top};
              })()`);
              assert.equal(alert.text,readings[name].mac_idle_alert);
              assert.equal(alert.hidden,!present);
              if(present) {
                assert.match(alert.text,/^MAC BLOCKED by research since \d\d:\d\d \(P15 F11 L0 run\): 7 steps wait for the Mac, idle 10 min;/);
                assert.equal(alert.color,alert.errorColor,'The Mac idle alert is not red.');
                assert.ok(alert.height>0 && alert.bottom<=alert.titleTop,'The alert is not above the title.');
              } else assert.equal(alert.height,0,'The clear alert keeps an empty line.');
              proof[name+'Alert']=alert;
            }
            const signedLegend=structuredClone(base), legendGib=1024**3;
            Object.assign(signedLegend.ram,{desktop_bytes:2*legendGib,agents_bytes:3*legendGib,
              other_programs_bytes:legendGib,programs:[],smaller_programs_bytes:legendGib,
              kernel_bytes:2*legendGib,compressed_swap_bytes:0,kernel_structures_bytes:2*legendGib,
              kernel_counters_bytes:0,kernel_no_counter_bytes:0,cache_bytes:2*legendGib,unattributed_bytes:0});
            await show(signedLegend);
            const unsignedWidths=await evaluate(`RAM_BLOCKS.map(([key])=>document.querySelector('#s-'+key).style.width)`);
            signedLegend.ram.unattributed_bytes=-legendGib;
            await show(signedLegend);
            const signedProof=await evaluate(`({
              total:document.querySelector('#v-g-else').textContent,
              unattributed:document.querySelector('#v-unattributed').textContent,
              tip:tipText('g-else',latest)[0],
              widths:RAM_BLOCKS.map(([key])=>document.querySelector('#s-'+key).style.width)
            })`);
            assert.equal(signedProof.total,'9.0 GiB','The legend total omits the negative reading.');
            assert.equal(signedProof.unattributed,'-1.0 GiB');
            assert.equal(signedProof.tip,'Everything else  9.0 GiB');
            assert.deepEqual(signedProof.widths,unsignedWidths,'The negative reading changes bar widths.');
            proof.signedLegend=signedProof;
            await show({...base, ram:{...base.ram, agreement:'disagree'}});
            const disagree=await evaluate(`(() => {
              const note=document.querySelector('#ram-disagree');
              return {note:note.hidden?'':note.textContent,bar:document.querySelector('#barwrap').getBoundingClientRect().height,
                scale:document.querySelector('#scale').hidden};
            })()`);
            assert.equal(disagree.note,'RAM readings do not agree: the named parts exceed the total.');
            assert.ok(disagree.bar>0,'A disagreement hides the memory bar.');
            assert.equal(disagree.scale,false,'A disagreement hides the scale.');
            proof.disagree=disagree;
            // Build tools and hana CI sit inside the queue cap: more of them leaves less free, and the cap stays.
            const gib=1024**3, capReading=structuredClone(base), known=value=>typeof value==='number'?value:0;
            Object.assign(capReading.ram,{build_tools_bytes:capReading.ram.build_tools_bytes+gib,
              sccache_bytes:capReading.ram.sccache_bytes+gib,ci_bytes:known(capReading.ram.ci_bytes)+gib/2,
              available_bytes:capReading.ram.available_bytes-3*gib/2,
              room_bytes:capReading.ram.room_bytes-3*gib/2});
            capReading.room-=1.5;
            capReading.taken=capReading.cap-capReading.room;
            await show(capReading);
            const capLine=await evaluate(`(() => {
              const line=document.querySelector('#walk .walk-bud');
              const track=document.querySelector('#walk .wrow[data-run] .track').getBoundingClientRect();
              // List 1092: the room bar is in the Waiting title row.
              const room=document.querySelector('#walk .walk-chart .queue-head .roomb')?.getBoundingClientRect();
              const memoryTools=document.querySelector('#s-tools').getBoundingClientRect();
              const memoryBar=document.querySelector('#barwrap .bar').getBoundingClientRect();
              const memoryCap=document.querySelector('#b-cap').getBoundingClientRect();
              const box=line?.getBoundingClientRect();
              const card=${comparisonImages} ? document.querySelector('#walk').closest('.card').getBoundingClientRect() : null;
              // The line stops at chart text, so the pixel check reads the longest part of it.
              const drawn=[...(line?.querySelectorAll('.cap-part')||[])];
              const part=(drawn.length?drawn:line?[line]:[]).map(element=>({element,box:element.getBoundingClientRect()}))
                .sort((a,b)=>b.box.height-a.box.height)[0];
              return {layout:document.querySelector('#walk').classList.contains('beside')?'beside':'stacked',present:!!line&&getComputedStyle(line).display!=='none'&&box.width>0&&box.height>0,
                left:box?box.left+1:null,top:part?.box.top,bottom:part?.box.bottom,roomRight:room?room.right:null,
                memoryTools:{left:memoryTools.left,right:memoryTools.right,width:memoryTools.width,
                  barLeft:memoryBar.left,capRight:memoryCap.right},
                expected:track.left+track.width*latest.cap*${gib}/latest.ram.total_bytes,color:part?getComputedStyle(part.element).borderLeftColor:'',
                scrollY,card:card ? {x:Math.floor(card.left),y:Math.floor(card.top+scrollY),width:Math.ceil(card.width)+1,height:Math.ceil(card.height)+1} : undefined};
            })()`);
            assert.ok(capLine.present,'The Running chart has no cap line.');
            assert.ok(capLine.memoryTools.width>0);
            assert.ok(Math.abs(capLine.memoryTools.left-capLine.memoryTools.barLeft)<=1,'Build tools do not start at the memory bar left edge.');
            assert.ok(capLine.memoryTools.right<capLine.memoryTools.capRight,'Build tools extend beyond the memory bar cap mark.');
            if(width===1400) assert.equal(capLine.layout,'beside','The Running chart stays stacked after a narrow page.');
            assert.ok(Math.abs(capLine.left-capLine.expected)<=1.5,'The cap line is off the cap value. '+JSON.stringify(capLine));
            assert.ok(Math.abs(capLine.roomRight-capLine.expected)<=1.5,'The room bar does not end at the cap. '+JSON.stringify(capLine));
            await checkPixel(capLine.left,(capLine.top+capLine.bottom)/2+capLine.scrollY,
              capLine.color,'The cap line pixels differ.');
            if (comparisonImages && width===1400) {
              await saveScreenshot(`${theme}-${width}-cap-line`,{captureBeyondViewport:true,clip:{...capLine.card,scale:1}});
            }
            if(comparisonImages&&theme==='dark'&&width===1400) {
              const clip=await evaluate(`(()=>{
                const memory=document.querySelector('#barwrap').getBoundingClientRect();
                const running=document.querySelector('#walk').closest('.card').getBoundingClientRect();
                return {x:running.left,y:memory.top+scrollY,width:running.width,height:running.bottom-memory.top,scale:1};
              })()`);
              await saveScreenshot('build-tools-inside-cap-dark-desktop',{captureBeyondViewport:true,clip});
              const legendClip=await evaluate(`(()=>{
                const box=document.querySelector('.legend-box .legend').getBoundingClientRect();
                return {x:Math.floor(box.left)-4,y:Math.floor(box.top+scrollY)-4,
                  width:Math.ceil(box.width)+8,height:Math.ceil(box.height)+8,scale:1};
              })()`);
              await saveScreenshot('legend-totals-dark-desktop',{captureBeyondViewport:true,clip:legendClip});
              // The user, 11-16: the legend starts collapsed under the memory bar.
              const closedClip=await evaluate(`(()=>{
                const legend=document.querySelector('.legend-box');
                legend.open=false;
                const card=legend.closest('.card').getBoundingClientRect();
                return {x:card.left,y:card.top+scrollY,width:card.width,height:card.height,scale:1};
              })()`);
              await saveScreenshot('legend-closed-dark-desktop',{captureBeyondViewport:true,clip:closedClip});
              await evaluate(`document.querySelector('.legend-box').open=true`);
            }
            proof.capLine=capLine;
            // Bars that add to more than the cap stop at the cap line; a cut bar ends in the cap color.
            const overReading=structuredClone(base), over=overReading.room+1;
            Object.assign(overReading.ram,{build_tools_bytes:overReading.ram.build_tools_bytes+over*gib,
              available_bytes:overReading.ram.available_bytes-over*gib,room_bytes:0});
            overReading.room=0;
            overReading.taken=overReading.cap+1;
            // A waiting step that needs more than the cap also stops at the cap line.
            overReading.waiters.find(row=>row.kind!=='cloud').need=overReading.cap+10;
            await show(overReading,true,false);
            const overCap=await evaluate(`(() => {
              const edge=document.querySelector('#walk .walk-bud').getBoundingClientRect().left+1;
              const bars=[...document.querySelectorAll('#walk .wrow .track .b:not(.row-progress):not(.seg-remote)')]
                .map(bar=>({cls:bar.className,right:bar.getBoundingClientRect().right}));
              const cut=document.querySelector('#walk .track .b.over-cap');
              return {edge,bars,cut:cut?getComputedStyle(cut).boxShadow:'',
                cap:getComputedStyle(document.querySelector('#walk .walk-bud .cap-part')||document.querySelector('#walk .walk-bud')).borderLeftColor};
            })()`);
            assert.ok(overCap.bars.length>0,'The over-cap chart draws no bars.');
            assert.ok(overCap.bars.some(bar=>bar.cls.includes('waitb')),'The over-cap chart draws no wait bar.');
            for(const bar of overCap.bars) assert.ok(bar.right<=overCap.edge+0.5,'A bar runs past the cap line. '+JSON.stringify({bar,edge:overCap.edge}));
            assert.ok(overCap.cut.includes(overCap.cap),'A bar cut at the cap has no cap-colored end. '+JSON.stringify(overCap));
            proof.overCap=overCap;
            // Build reserves that do not fit under the cap: the Running header names the amount over the cap.
            const shortReading=structuredClone(base);
            // The running build reserves all of free and 4 GiB more, so its reserve fills the cap.
            const shortRun=shortReading.walk.find(row=>row.kind!=='cloud'&&!row.ci&&typeof row.reserved==='number');
            shortRun.reserved+=shortReading.room+4;
            if(typeof shortReading.reserved==='number') shortReading.reserved+=shortReading.room+4;
            Object.assign(shortReading.ram,{build_covered_bytes:shortReading.ram.build_covered_bytes+shortReading.ram.room_bytes,room_bytes:0});
            Object.assign(shortReading.ram,{build_target_bytes:shortReading.ram.build_covered_bytes+4*gib,build_missing_bytes:4*gib,shortfall_bytes:4*gib});
            Object.assign(shortReading,{room:0,taken:shortReading.cap,shortfall:4});
            delete shortReading.build_reserve;
            await show(shortReading);
            if(comparisonImages&&theme==='dark'&&width===1400) {
              const shortClip=await evaluate(`(()=>{
                const alert=document.getElementById('mac-idle-alert').getBoundingClientRect();
                const running=document.querySelector('#walk').closest('.card').getBoundingClientRect();
                return {x:running.left,y:alert.top+scrollY,width:running.width,height:running.bottom-alert.top,scale:1};
              })()`);
              await saveScreenshot('over-cap-dark-desktop',{captureBeyondViewport:true,clip:shortClip});
            }
            // The user, 11-17: a short reserve has a red outline, one alert line names it, and its tooltip names the missing part.
            const overBar=await evaluate(`(() => {
              const outline=id=>({short:document.getElementById(id).classList.contains('short-reserve'),
                shadow:getComputedStyle(document.getElementById(id)).boxShadow});
              const probe=document.createElement('i');
              probe.style.color='var(--error)';
              document.body.append(probe);
              const errorColor=getComputedStyle(probe).color;
              probe.remove();
              const alert=document.getElementById('mac-idle-alert');
              return {reserved:outline('s-reserved'),safety:outline('s-safety'),swap:outline('s-swap'),errorColor,
                alert:alert.hidden?'':alert.textContent,old:['b-overlay','b-over','bc-reserved'].filter(id=>document.getElementById(id)),
                tip:Object.fromEntries(tooltipRows('reserved',latest).map(row=>[row.label,row.value]))};
            })()`);
            assert.equal(overBar.reserved.short,true,'Build reserved has no red outline when it is short.');
            assert.ok(overBar.reserved.shadow.includes(overBar.errorColor),'The short outline is not the error color. '+JSON.stringify(overBar));
            assert.equal(overBar.safety.short,false);
            assert.equal(overBar.swap.short,false);
            assert.deepEqual(overBar.old,[],'The old over-cap drawing is still on the page.');
            assert.match(overBar.alert,/Free RAM is short by 4\.0 GiB\. Build reserved holds [0-9.]+ of [0-9.]+ GiB\./);
            assert.equal(overBar.tip['Not covered'],'4.0 GiB');
            assert.equal(await evaluate(`document.getElementById('s-ci') === null`),true);
            proof.overBar=overBar;
            // The user, 11-30 (List 891): taken past the cap runs over the dashed cap line, with a callout for the part over the cap.
            const overHeader=await evaluate(`(() => {
              const box=id=>document.getElementById(id).getBoundingClientRect();
              return {taken:document.querySelector('#tv-taken').textContent,over:document.querySelector('#tv-over').textContent,
                overShown:!document.querySelector('#taken-over').hidden,cap:document.querySelector('#bv-cap').textContent,
                overColor:getComputedStyle(document.querySelector('#taken-over')).borderTopColor,
                capColor:getComputedStyle(document.querySelector('#b-cap')).borderLeftColor,
                takenRight:box('taken').right,overLeft:box('taken-over').left,capLine:box('cap-line').left+1,capRight:box('b-cap').right,
                hover:tipText('taken',latest)[1],rows:tooltipRows('taken',latest)};
            })()`);
            // Taken counts the full reserve, so it reads 4 GiB more than the cap.
            assert.equal(overHeader.overShown,true,'The over-cap callout is hidden.');
            assert.equal(overHeader.over,'4.0');
            assert.equal(overHeader.overColor,overHeader.capColor,'The over-cap part is not in the cap color.');
            assert.ok(Math.abs(overHeader.overLeft-overHeader.capLine)<=2,'The over-cap part does not start at the cap line. '+JSON.stringify(overHeader));
            assert.ok(Math.abs(overHeader.capRight-overHeader.capLine)<=2,'The cap line is not at the cap brace end. '+JSON.stringify(overHeader));
            assert.ok(overHeader.takenRight>overHeader.capLine+10,'The taken bar does not pass the cap line. '+JSON.stringify(overHeader));
            const fields=Object.fromEntries(overHeader.rows.map(row=>[row.label,row.value]));
            assert.equal(overHeader.taken,fields.Taken.split(' ')[0]);
            assert.equal(overHeader.cap,fields['Queue cap'].split(' ')[0]);
            assert.equal(fields['Over cap'],'4.0 GiB');
            assert.equal(fields['+ Full reserve'],overBar.tip['Target']);
            assert.ok(!('+ Build reserved' in fields),overHeader.hover);
            // Taken includes the full reserve. The difference from the cap is the uncovered reserve.
            const header={taken:Number.parseFloat(overHeader.taken),cap:Number.parseFloat(overHeader.cap),over:Number.parseFloat(overHeader.over)};
            const tip={builds:parseFloat(fields.Builds),reserved:parseFloat(fields['+ Full reserve']),
              taken:parseFloat(fields.Taken),over:parseFloat(fields['Over cap']),cap:parseFloat(fields['Queue cap'])};
            assert.ok(Math.abs(tip.builds+tip.reserved-tip.taken)<=0.15,'Builds + Build reserved is not Taken. '+JSON.stringify(tip));
            assert.ok(Math.abs(tip.taken-tip.cap-tip.over)<=0.15,'Taken - Queue cap is not the amount over the cap. '+JSON.stringify(tip));
            assert.deepEqual([header.taken,header.cap,header.over],[tip.taken,tip.cap,tip.over],'The taken bar and its tooltip differ.');
            const plainHeader=await (async()=>{await show(base);return evaluate(`(() => ({overShown:!document.querySelector('#taken-over').hidden,
              takenRight:document.getElementById('taken').getBoundingClientRect().right,
              capLine:document.getElementById('cap-line').getBoundingClientRect().left+1}))()`);})();
            assert.equal(plainHeader.overShown,false,'The taken bar shows an over-cap part when nothing is over the cap.');
            assert.ok(plainHeader.takenRight<=plainHeader.capLine+2,'The taken bar passes the cap line under the cap. '+JSON.stringify(plainHeader));
            assert.equal(await evaluate(`document.querySelectorAll('.short-reserve').length`),0,'A reserve has a red outline when nothing is short.');
            proof.overHeader=overHeader;
            // The cap line shows with cloud rows on the page.
            const cloudReading=structuredClone(base);
            cloudReading.walk.push({kind:'cloud',name:'cloud merge',showrunner:'fixture-owner',unit:'cloud',pid:31,detail:'cloud',
              machine:'aws',vcpus:32,state:'setup',status:'setup · boot · us-east-2, zone c',
              progress:{kind:'NoProgress',reason:'no current counter'},stale:false,late_age:'',started_at:base.read_at-60});
            cloudReading.waiters.push({kind:'cloud',name:'cloud wait',showrunner:'fixture-owner',unit:'cloud',pid:32,detail:'cloud',
              machine:'aws',status:'waits for a cloud slot: 9 of 9 in use',progress:{kind:'NoProgress',reason:'waiting'},since:base.read_at-60});
            await show(cloudReading);
            const capParts=await evaluate(`(() => {
                  const line=document.querySelector('.walk-chart .walk-bud');
                  // A page without line parts draws the whole line on its own box.
                  const drawn=[...line.querySelectorAll('.cap-part')];
                  return (drawn.length?drawn:[line]).filter(part=>parseFloat(getComputedStyle(part).borderLeftWidth)>0&&
                    getComputedStyle(part).borderLeftColor!=='rgba(0, 0, 0, 0)').length;
                })()`);
            assert.ok(capParts>0,'The cap line shows.');
            await show(capReading);
            // The user, 11-15: the queue cap brace runs from 0 to the end of free, under the bar.
            const barMark=await evaluate(`(() => {
              const cap=document.querySelector('#barwrap #b-cap'), free=document.querySelector('#barwrap #b-room');
              const bar=document.querySelector('#barwrap .bar').getBoundingClientRect(), box=cap?.getBoundingClientRect();
              const card=${comparisonImages} ? document.querySelector('#barwrap').closest('.card').getBoundingClientRect() : null;
              return {present:!!cap&&!cap.hidden&&getComputedStyle(cap).display!=='none'&&box.height>0,
                label:cap?cap.querySelector('.brace-label').textContent:'',left:box?.left,right:box?.right,
                freeRight:free?.getBoundingClientRect().right,barLeft:bar.left,below:box?box.top>=bar.bottom-1:false,
                expected:bar.left+bar.width*latest.cap*${gib}/latest.ram.total_bytes,bottom:box?.bottom,
                color:cap?getComputedStyle(cap).borderBottomColor:'',scrollY,
                card:card ? {x:Math.floor(card.left),y:Math.floor(card.top+scrollY),width:Math.ceil(card.width)+1,height:Math.ceil(card.height)+1} : undefined};
            })()`);
            assert.ok(barMark.present,'The memory bar has no queue cap brace.');
            // The user, 11-30 (List 891): the cap brace label carries its unit, since the Memory head no longer shows the cap.
            assert.match(barMark.label,new RegExp(capReading.cap.toFixed(1).replace('.','\\.')+' GiB$'));
            assert.ok(barMark.below,'The queue cap brace is not under the bar.');
            assert.ok(Math.abs(barMark.left-barMark.barLeft)<=1.5,'The queue cap does not start at 0. '+JSON.stringify(barMark));
            assert.ok(Math.abs(barMark.right-barMark.expected)<=1.5,'The queue cap brace is off the cap value. '+JSON.stringify(barMark));
            assert.ok(Math.abs(barMark.freeRight-barMark.expected)<=1.5,'Free does not end at the queue cap. '+JSON.stringify(barMark));
            await checkPixel((barMark.left+barMark.right)/2,barMark.bottom-1+barMark.scrollY,
              barMark.color,'The queue cap brace pixels differ.');
            if (comparisonImages && width===1400) {
              await saveScreenshot(`${theme}-${width}-bar-cap`,{captureBeyondViewport:true,clip:{...barMark.card,scale:1}});
            }
            proof.barMark=barMark;
            // Use the pending and refused notices from the memory feed test.
            await show({...base, move_notices:[
              {unit:'report', detail:'Not applied: no grant missing'},
              {unit:'report', detail:'Move saved at 08:30 PST, waiting for the queue'},
            ]});
            const notices = await evaluate(`(() => {
              const panel = document.querySelector('#move-notices');
              return {visible:!!panel?.getClientRects().length,
                lines:[...(panel?.children ?? [])].map(row => row.textContent)};
            })()`);
            assert.deepEqual(notices, {visible:true, lines:[
              'report: Not applied: no grant missing',
              'report: Move saved at 08:30 PST, waiting for the queue',
            ]}, 'The page must show the pending and refused move notices.');
            await show(base);

            for (const state of ['idle','waiting','unmatched','busy']) {
              const ciReading=structuredClone(base);
              ciReading.walk.push({name:'hana CI',ci:true,admitted:state==='busy',queued:false,used:0.125,reserved:0,
                counted:0,started_at:fixtureTime-60,unit:'hana-ci.slice',machine:'fixture',pid:701,vcpus:4,
                progress:{kind:'NoProgress',reason:'no admission counter'},ci_runners:[{state:state==='waiting'||state==='unmatched'?'busy':state}]});
              ciReading.ci_ram=0.125;
              ciReading.ram.ci_bytes=known(ciReading.ram.ci_bytes)+gib/8;
              ciReading.ram.available_bytes-=gib/8;
              ciReading.ram.room_bytes-=gib/8;
              ciReading.room-=0.125;
              ciReading.taken=ciReading.cap-ciReading.room;
              await show(ciReading);
              const ciProof=await evaluate(`(() => {
                const key=proofTip('row',latest.walk.length-1);
                const table=document.querySelector('.walk-table tr[data-tip="'+key+'"]');
                const chart=document.querySelector('.wrow[data-tip="'+key+'"]');
                return {table:!!table,chart:!!chart,stage:table?.querySelector('.place').textContent,
                  taken:document.querySelector('#tv-taken').textContent,ci:latest.ci_ram,
                  builds:document.querySelector('#v-g-builds').textContent,
                  reserved:document.querySelector('#v-reserved').textContent,cap:document.querySelector('#v-cap').textContent};
              })()`);
              assert.equal(ciProof.table,false);
              assert.equal(ciProof.chart,false);
              assert.equal(ciProof.ci,0.125);
              const takenTenths=memoryTenths(ciProof.builds)+memoryTenths(ciProof.reserved);
              assert.equal(ciProof.taken,(takenTenths/10).toFixed(1));
            }
            await show(base);

            await show(readings.mac_three);
            const macProof=await evaluate(`(() => {
              const rows=latest.walk.map((row,index)=>({row,index})).filter(({row})=>row.kind==='mac-build');
              const trackWidth=document.querySelector('#walk .track').getBoundingClientRect().width;
              const totalBytes=latest.ram.total_bytes;
              const totalGiB=recorded(totalBytes) && totalBytes>0 ? totalBytes/GIB : latest.total;
              const unit=trackWidth/totalGiB;
              return rows.map(({row,index})=>{
                const chart=document.querySelector('.wrow[data-run="'+proofRun(index)+'"]');
                const table=document.querySelector('.walk-table tr[data-tip="'+proofTip('row',index)+'"]');
                return {owner:chart.querySelector('.owner').textContent,
                  jobs:document.querySelector('tr[data-tip="'+proofTip('row',index)+'"] .vcpus').textContent,
                  name:chart.querySelector('.name').textContent,stage:table.querySelector('.place').textContent,
                  step:table.querySelector('.step').textContent,percent:table.querySelector('.done').textContent,
                  underBar:!!chart.querySelector('.progress-amount'),
                  used:chart.querySelector('.seg-remote').getBoundingClientRect().width,
                  color:getComputedStyle(chart.querySelector('.seg-remote')).backgroundColor,
                  expected:row.used*unit,hatched:!!chart.querySelector('.hatch'),
                  tip:tooltipHtml(proofTip('row',index),latest),
                  chartTop:chart.getBoundingClientRect().top-document.querySelector('.walk-chart-head').getBoundingClientRect().bottom,
                  tableTop:table.getBoundingClientRect().top-document.querySelector('.walk-table thead tr').getBoundingClientRect().bottom};
              });
            })()`);
            assert.equal(macProof.length,3);
            assert.deepEqual(macProof.map(row=>row.name),['trunk-p172-assembly-rows','trunk','cargo-liner']);
            assert.deepEqual(macProof.map(row=>row.percent),['60.4%','64.7%','98.3%']);
            assert.deepEqual(macProof.map(row=>row.step),['build','nextest','nextest']);
            assert.deepEqual(macProof.map(row=>row.owner),['','hana','']);
            assert.deepEqual(macProof.map(row=>row.jobs),['—','12','6']);
            for(const row of macProof) {
              assert.equal(row.stage,'building');
              assert.ok(Math.abs(row.used-row.expected)<1);
              assert.equal(row.hatched,false);
              assert.equal(row.underBar,false);
              assert.ok(Math.abs(row.chartTop-row.tableTop)<1);
              assert.ok(/<dt>In queue cap<\/dt><dd>no<\/dd>/.test(row.tip));
            }
            for (const [reading, status] of [
              [readings.mac_failed, 'Mac reading is old · age 9m'],
              [readings.mac_not_read, 'Mac not read yet'],
            ]) {
              await show(reading);
              const failedMac=await evaluate(`({text:document.querySelector('#walk').textContent,
                unknown:document.querySelector('.walk-table tr[data-tip="'+proofTip('row',latest.walk.findIndex(row=>row.kind==='mac-unavailable'))+'"] .place').textContent})`);
              assert.ok(failedMac.text.includes(status));
              assert.ok(!failedMac.text.includes('private raw error'));
              assert.ok(!failedMac.text.includes('Progress unavailable: Mac process'));
              assert.equal(failedMac.unknown,'—');
            }
            await show(base);

            // Waiting step names must leave Duration and Step in place.
            const positions=()=>evaluate(`(() => {
              const row=document.querySelector('.walk-table tr[data-tip^="row:"]');
              return ['.duration','.step'].map(selector=>{
                const r=row.querySelector(selector).getBoundingClientRect(); return {left:r.left,width:r.width};
              });
            })()`);
            const withoutWait=structuredClone(base);
            withoutWait.waiters=[];
            await show(withoutWait);
            const beforeWait=await positions();
            const waiting=structuredClone(base);
            waiting.waiters=structuredClone(readings.spacing.waiters);
            waiting.waiters[0].detail='handler';waiting.waiters[0].pid=51;
            await show(waiting);
            const afterWait=await positions();
            for(let index=0;index<beforeWait.length;index++) {
              assert.ok(Math.abs(beforeWait[index].left-afterWait[index].left)<=1,'A waiting row moves a table column. '+JSON.stringify({width,theme,beforeWait,afterWait}));
              if(index===0) assert.ok(Math.abs(beforeWait[index].width-afterWait[index].width)<=1,
                'A waiting row changes the Duration width. '+JSON.stringify({width,theme,beforeWait,afterWait}));
            }
            const longStep = 'check generated-artifacts-and-cross-platform-test-manifests';
            const waiter = waiting.waiters[0];
            waiter.name = waiter.name.split(': ', 1)[0] + ': ' + longStep;
            if (waiter.title) waiter.title.step = longStep;
            await show(waiting);
            const longName = await evaluate(`(() => {
              const row = document.querySelector('.walk-table tr.wait');
              return {step:row.querySelector('.step').textContent, tip:tipText(row.dataset.tip, latest)[0]};
            })()`);
            assert.equal(longName.step, longStep);
            const afterLongWait = await positions();
            for (let index = 0; index < beforeWait.length; index++) {
              assert.ok(Math.abs(beforeWait[index].left - afterLongWait[index].left) <= 1,
                'A long waiting step moves a table column. ' + JSON.stringify({width,theme,beforeWait,afterLongWait}));
              assert.ok(Math.abs(beforeWait[index].width - afterLongWait[index].width) <= 1,
                'A long waiting step changes a column width. ' + JSON.stringify({width,theme,beforeWait,afterLongWait}));
            }
            assert.ok(longName.tip.includes(longStep), 'The waiting row tooltip omits the full step name.');
            if (width === 900 || width === 1400) {
              const onlyWaiting = structuredClone(waiting);
              onlyWaiting.walk = [];
              const cargoStyle = onlyWaiting.waiters[0];
              cargoStyle.unit = '';
              cargoStyle.name = 'cargo-liner: build cargo-style';
              cargoStyle.title = {unit:'', step:cargoStyle.name};
              await show(onlyWaiting);
              const waitingLayout = () => evaluate(`(() => {
                const table = document.querySelector('.walk-table');
                const text = table.querySelector('tr.wait .step .cell-text');
                const columns = ['.duration','.step'].map(selector => {
                  const {left, width} = table.querySelector('thead ' + selector).getBoundingClientRect();
                  return {left, width};
                });
                return {columns, step:text.textContent, running:table.querySelectorAll('tr[data-tip^="row:"]').length};
              })()`);
              const cargoLayout = await waitingLayout();
              assert.equal(cargoLayout.running, 0);
              assert.equal(cargoLayout.step, 'build cargo-style');
              onlyWaiting.waiters = structuredClone(waiting.waiters);
              await show(onlyWaiting);
              const changedLayout = await waitingLayout();
              assert.deepEqual(changedLayout.columns, cargoLayout.columns,
                'Changing the waiting rows moves the columns with no running steps.');
              if (width === 1400) {
                const setWidth = width => call('Emulation.setDeviceMetricsOverride',
                  {width,height:1200,deviceScaleFactor:1,mobile:false});
                cargoStyle.targets = ['natedev','mac'];
                await setWidth(1440);
                const dualTargets = structuredClone(base);
                dualTargets.walk = [
                  structuredClone(readings.verify_calls.walk.find(row => row.queued && row.verify)),
                  structuredClone(readings.mac_three.walk.find(row => row.kind === 'mac-build')),
                ];
                dualTargets.walk[0].machine = 'natedev';
                dualTargets.walk[1].machine = 'mac';
                dualTargets.waiters = [];
                await show(dualTargets);
                const emptyQueue = await positions();
                dualTargets.waiters = [{...cargoStyle, unit:'cargo-liner', title:{unit:'cargo-liner',step:'build cargo-style'}}];
                await show(dualTargets);
                assert.equal(await evaluate("document.querySelectorAll('tr.wait td.machine .machine-icon').length"), 2);
                const twoIcons = await positions();
                dualTargets.waiters = structuredClone(readings.three_target_gate_wait.waiters);
                await show(dualTargets);
                assert.deepEqual(await evaluate(`[...document.querySelectorAll('tr.wait td.machine .machine-icon')]
                  .map(icon => icon.dataset.machine)`), ['natedev','mac-linux','hana-gpu']);
                const threeIcons = await positions();
                const columnsStay = withIcons => emptyQueue.every((column, index) =>
                  column.left === withIcons[index].left && column.width === withIcons[index].width);
                const twoStay = columnsStay(twoIcons);
                const threeStay = columnsStay(threeIcons);
                assert.ok(twoStay && threeStay, 'A waiting row moves Duration or Step. ' +
                  JSON.stringify({theme, emptyQueue, twoIcons, threeIcons, twoStay, threeStay}));
                await setWidth(width);
              }
            }
            const absent=structuredClone(base);
            const absentRun=absent.walk.find(row=>row.queued);
            absentRun.unit='';absentRun.showrunner='';delete absentRun.machine;
            delete absentRun.caller;
            delete absentRun.owner_text;
            await show(absent);
            const absentCells=await evaluate(`({step:document.querySelector('.walk-table tbody .step').textContent,
              owner:document.querySelector('.wrow[data-run] .owner').textContent,
              machine:document.querySelector('.walk-table td.machine').textContent})`);
            // A row with no unit starts with the owner before ": " in its name, and its step goes in Step.
            assert.equal(absentCells.step,'nextest');assert.equal(absentCells.owner,'');assert.equal(absentCells.machine,'—');

            await show(readings.step_unknown);
            const unknown = await evaluate(`(() => {
              const rows = [...document.querySelectorAll('.wrow[data-run], .wrow.wait')];
              const unrecorded = value => !value || value === '—' || value === 'owner not recorded';
              return rows.flatMap(chart => {
                const row = stepRow(chart.dataset.tip, latest);
                if (!unrecorded(row.unit) || !unrecorded(row.showrunner)) return [];
                const name = chart.querySelector('.name');
                const step = document.querySelector('tr[data-tip="' + chart.dataset.tip + '"] .step');
                return [{key:chart.dataset.tip, source:row.name, name:name.textContent, step:step.textContent,
                  owner:chart.querySelector('.owner').textContent,
                  staffColor:!!name.querySelector('.staff-name') || !!step.querySelector('.staff-name'),
                  plainColor:getComputedStyle(name).color === getComputedStyle(chart).color &&
                    getComputedStyle(step).color === getComputedStyle(step.parentElement).color}];
              });
            })()`);
            assert.ok(unknown.some(row => row.key.startsWith('row:')));
            assert.ok(unknown.some(row => row.key.startsWith('wait:')));
            for (const row of unknown) {
              const [name, ...step] = row.source.split(': ');
              assert.equal(row.name, name, row.key);
              assert.equal(row.step, step.join(': '), row.key);
              assert.equal(row.owner, '', row.key);
              assert.ok(row.plainColor && !row.staffColor, row.key + ' uses a staff color.');
            }

            for (const [name, expected] of [['pressure','memory'],['spacing','its turn'],['head','its turn']]) {
              await show(readings[name]);
              const state=await evaluate(`({list:document.querySelector('#head-line,#wait-reasons'),
                hover:tipText(proofTip('wait', 0),latest)[1], rows:document.querySelectorAll('.wrow[data-run]').length})`);
              assert.equal(state.list,null,'The removed list remains.');
              assert.ok(state.hover.includes(expected), name+' has no hover reason.');
              assert.ok(state.rows > 0);
              if(name==='spacing'&&theme==='dark'&&width===1400) {
                const clip=await evaluate(`(() => {
                  const row=document.querySelector('.walk-table tr[data-tip="' + proofTip('wait', 0) + '"]');
                  row.scrollIntoView({block:'center'});
                  const box=row.getBoundingClientRect();
                  showTip(proofTip('wait', 0),(box.left+box.right)/2,box.top);
                  const tooltip=document.querySelector('#tip');
                  if (!${comparisonImages}) return {text:tooltip.textContent};
                  const tipBox=tooltip.getBoundingClientRect();
                  const left=Math.min(box.left,tipBox.left)-4,top=Math.min(box.top,tipBox.top)-4;
                  return {text:tooltip.textContent,clip:{x:left+scrollX,y:top+scrollY,
                    width:Math.max(box.right,tipBox.right)-left+4,
                    height:Math.max(box.bottom,tipBox.bottom)-top+4,scale:1}};
                })()`);
                assert.ok(clip.text.includes(expected),'The waiting tooltip omits the explanation.');
                await saveScreenshot('start-spacing-dark-desktop',{captureBeyondViewport:true,clip:clip.clip});
                await evaluate("hideTip();window.scrollTo(0,0)");
              }
            }
            await show(readings.cargo_folder);
            const folderWait = await evaluate(`(() => {
              const tip = proofTip('wait', 0);
              const row = document.querySelector('.wrow.wait[data-tip="' + tip + '"]');
              const result={note:row.querySelector('.wait-note')?.textContent,reason:tipText(tip,latest)[1]};
              if (!${comparisonImages}) return result;
              row.scrollIntoView({block:'center'});
              const box = row.getBoundingClientRect();
              return {...result,clip:{x:box.x+scrollX,y:box.y+scrollY,width:box.width,height:box.height,scale:1}};
            })()`);
            assert.equal(folderWait.note, 'waits for the build in the same Cargo folder');
            assert.match(folderWait.reason, /the build in the same Cargo folder/);
            if (theme === 'dark' && width === 1400) {
              await saveScreenshot('cargo-folder-dark-desktop',{captureBeyondViewport:true,clip:folderWait.clip});
            }
            for(const name of ['head_memory','head_shortfall','head_swap_shortfall']) {
              await show(readings[name]);
              const headProof=await evaluate(`(() => {
                const rows=latest.waiters[0].head_room.rows;
                const group=document.querySelector('.cap-group');
                const legend=Object.fromEntries([...group.querySelectorAll('.row')].map(row=>[
                  row.querySelector('.name').textContent,{value:row.querySelector('.v').textContent}]));
                return {removed:document.querySelector('#head-line,#admission-terms,#admission-check-rows')===null,
                  values:Object.fromEntries(tooltipRows(proofTip('wait', 0),latest).filter(row=>rows.some(term=>term.label===row.label))
                    .map(row=>[row.label.replace(/^[−=] /,''),row.value])),
                  all:latest.waiters[0].head_room.rows.map(row=>row.gib),
                  hover:tipText(proofTip('wait', 0),latest)[1],capHover:tipText('cap',latest)[1],legend,reservedNote:document.querySelector('#reserved-note').textContent,
                  covered:document.querySelector('#v-reserved').textContent};
              })()`);
              assert.ok(headProof.removed,'The removed Head line returns.');
              // The user, 11-30 (List 880): the waiting tooltip shows no Queue cap terms; the legend shows them.
              assert.deepEqual(Object.keys(headProof.values),[],'The head tooltip shows a queue cap term.');
              for(const label of ['Queue cap','Builds','Build reserved','Free'])
                assert.ok(!headProof.hover.includes(label+'  '),'The head tooltip shows the term: '+label);
              const tenths=memoryTenths;
              assert.ok(Math.abs(tenths(headProof.legend['Queue cap'].value)-tenths(headProof.legend.Builds.value)
                -tenths(headProof.legend['Build reserved'].value)-tenths(headProof.legend.Free.value))<=2);
              assert.ok(!headProof.hover.includes('Safety net') && !headProof.hover.includes('Swap coming back'));
              assert.ok(!headProof.capHover.includes('Safety net') && !headProof.capHover.includes('Swap coming back'));
              const ram=readings[name].ram;
              assert.ok(!headProof.hover.includes('outside the cap'),'The head tooltip explains the queue cap: '+headProof.hover);
              assert.ok(headProof.capHover.includes('What builds may use'),'The queue cap tooltip omits its caption');
              assert.equal(headProof.legend['Build reserved'].value,(ram.build_covered_bytes/gib).toFixed(1)+' GiB');
              assert.ok(ram.build_target_bytes>ram.build_covered_bytes,'The fixture has no uncovered build reserve.');
              if(name==='head_swap_shortfall') assert.ok(ram.swap_target_bytes>ram.swap_covered_bytes);
              if(name==='head_memory'&&theme==='dark'&&width===1400) {
                const clip=await evaluate(`(() => {
                  const card=document.querySelector('#barwrap').closest('.card').getBoundingClientRect();
                  const legend=document.querySelector('.legend-box').getBoundingClientRect();
                  const row=document.querySelector('.walk-table tr[data-tip="' + proofTip('wait', 0) + '"]').getBoundingClientRect();
                  const groups=[...document.querySelectorAll('.legend-group')].map(group=>group.getBoundingClientRect());
                  showTip(proofTip('wait', 0),card.right-140,row.top);
                  const popup=document.querySelector('#tip');
                  const legendRight=Math.max(...groups.map(group=>group.right));
                  const beside=card.right-legendRight>=popup.offsetWidth+24;
                  const top=beside?legend.top+36:Math.max(...groups.map(group=>group.bottom))+18;
                  placeTip(card.right-popup.offsetWidth/2-8,top+popup.offsetHeight+14);
                  const tip=popup.getBoundingClientRect();
                  if(groups.some(group=>group.left<tip.right&&group.right>tip.left&&group.top<tip.bottom&&group.bottom>tip.top)) {
                    throw new Error('The head tooltip covers a legend group.');
                  }
                  if (!${comparisonImages}) return;
                  return {x:card.left,y:card.top+scrollY,width:Math.max(card.right,tip.right+8)-card.left,
                    height:Math.max(row.bottom,tip.bottom)-card.top+8,scale:1};
                })()`);
                await saveScreenshot('head-tooltip-dark-desktop',{captureBeyondViewport:true,clip});
              }
              proof[name]=headProof;
            }
            await show(base);
            const reserveNotes=await evaluate(`['reserved-note','safety-note','swap-note'].map(id=>document.getElementById(id).textContent)`);
            assert.deepEqual(reserveNotes,['Running builds grow into it.','A fixed setting.','RAM held for swap that comes back.']);
            for (const name of ['old_cap','missing_cap','missing_use']) {
              await show(readings[name]);
              const state=await evaluate(`({rows:document.querySelectorAll('.wrow[data-run]').length,
                cap:!document.querySelector('#b-cap').hidden || !document.querySelector('#cap-line').hidden, note:document.querySelector('#cap-reason').textContent,
                room:document.querySelector('#v-room').textContent})`);
              assert.equal(state.cap, false, 'The missing cap has a cap brace or cap line.');
              assert.ok(state.rows > 0);
              assert.equal(state.room, proof.room);
              const [reason, ...amounts] = state.note.split('; ');
              assert.match(reason, /unavailable/);
              if (name==='missing_use') assert.match(reason, /private memory.stat is missing/);
              assert.deepEqual(amounts.map(term => term.replace(/ [^ ]+ GiB$/, '')),
                ['free RAM', 'safety', 'swap coming back', 'kept aside', 'room']);
              if (name === 'missing_cap') {
                const checkColumns = () => evaluate(`(() => {
                  const scroll = document.querySelector('.walk-scroll');
                  const dialog = document.querySelector('#review-new-item');
                  const positions = () => {
                    scroll.scrollLeft = 0;
                    const columns = [...scroll.querySelectorAll('th[scope="col"]:not(.row-action, .kill)')].map(cell => {
                      const {left, width} = cell.getBoundingClientRect();
                      return {left, width, padding: getComputedStyle(cell).paddingRight};
                    });
                    return {columns, tight: document.querySelector('#walk').classList.contains('tight')};
                  };
                  fitLabels();
                  const withAction = positions();
                  dialog.removeAttribute('id');
                  fitLabels();
                  const withoutAction = positions();
                  dialog.id = 'review-new-item';
                  fitLabels();
                  scroll.scrollLeft = scroll.scrollWidth;
                  const action = scroll.querySelector('.row-add').getBoundingClientRect();
                  const clip = scroll.getBoundingClientRect();
                  const reachable = scroll.scrollLeft > 0 && action.left >= clip.left && action.right <= clip.right;
                  scroll.scrollLeft = 0;
                  return {withAction, withoutAction, reachable};
                })()`);
                for (const capWidth of new Set([width, 390])) {
                  if (capWidth !== width) await call('Emulation.setDeviceMetricsOverride',
                    {width:capWidth,height:1200,deviceScaleFactor:1,mobile:false});
                  const {withAction, withoutAction, reachable} = await checkColumns();
                  if (capWidth === 390) assert.ok(withAction.tight, 'The no-cap proof needs compact gaps at 390 px.');
                  assert.deepEqual(withAction, withoutAction, `The action moves data columns with no cap at ${capWidth} px.`);
                  assert.ok(reachable, `The action is clipped with no cap at ${capWidth} px.`);
                }
                if (width !== 390) await call('Emulation.setDeviceMetricsOverride',
                  {width,height:1200,deviceScaleFactor:1,mobile:false});
              }
            }
            for (const name of ['empty_report','missing_report']) {
              await show(readings[name]);
              const state=await evaluate(`({history:document.querySelector('#builds-costs-dialog').textContent,
                top:document.querySelector('#report-top').textContent, rows:document.querySelectorAll('.wrow[data-run]').length})`);
              assert.ok(state.rows>0);
              if(name==='missing_report') {
                assert.match(state.history,/private index is missing/);
                assert.match(state.top,/private index is missing/);
              } else {
                assert.match(state.top,/no data yet/i);
                assert.match(state.top,/2026/);
              }
            }
            await show(readings.shrink);
            assert.equal(await evaluate("document.querySelector('#walk .queue-title').textContent"),
              'Queued, in order of submission (0)');
            assert.equal(await evaluate("document.querySelectorAll('#walk .wrow.wait, #walk tr.wait').length"),0);
            // The tooltip shows 'second nextest', a step that the smaller reading no longer has.
            await evaluate(`showTip('${proofTip('row',0,readings.shrink)}',200,200)`);
            const smaller=structuredClone(base);
            smaller.walk=smaller.walk.filter(row=>!row.queued);
            smaller.waiters=[];
            await show(smaller,false);
            const shrink=await evaluate(`({rows:document.querySelectorAll('.wrow[data-run]').length,
              tooltip:document.querySelector('#tip').textContent, text:document.querySelector('#walk').textContent})`);
            assert.equal(shrink.rows, 0, 'The smaller reading keeps an old running row.');
            assert.ok(!shrink.text.includes('second nextest'));
            assert.equal(shrink.tooltip,'','The smaller reading keeps an old hover.');
          }
        }
        await show(base);
        const failures=await evaluate(`(async()=>{
          const originalFetch=window.fetch, originalNow=Date.now;
          const originalRender=window.render;
          const reading=structuredClone(latest);
          let now=Date.now();
          Date.now=()=>now;
          window.render=window.renderReading;
          const refresh=createPageRefresh(tick);
          const line=document.querySelector('[data-page-status]');
          const part=name=>line.querySelector('[data-status-'+name+']');
          const ageLimit=JSON.parse(line.dataset.statusOptions).ageLimit;
          const states=[];
          const snapshot=name=>states.push({name,state:line.dataset.state,
            reason:part('reason').textContent,age:part('age').textContent,ageHidden:part('age').hidden,
            cards:[...document.querySelectorAll('.card')].map(card=>card.innerHTML).join('')
              .replace(/<div class="last-reading"[^>]*>[^<]*<.div>/,''),
            cardsVisible:[...document.querySelectorAll('.card')].map(card=>card.checkVisibility({checkVisibilityCSS:true,checkOpacity:true})),
            lastReading:document.querySelector('#last-reading').hidden?'':document.querySelector('#last-reading').textContent,
            rows:document.querySelectorAll('.wrow').length,
            word:part('word').textContent,
            icons:[...line.querySelectorAll('[data-status-icon]')].filter(icon=>!icon.hidden).map(icon=>icon.dataset.statusIcon),
            timingsHidden:part('trip').hidden&&part('render').hidden,
            position:getComputedStyle(line.closest('.page-top')).position});
          const good=async()=>{
            reading.read_at=now/1000;
            reading.fresh_until=reading.read_at+ageLimit;
            window.fetch=async()=>({ok:true,json:async()=>reading});
            await refresh.refresh(); fitLabels();
          };
          try {
            window.fetch=async()=>({ok:true,json:async()=>({ok:false})});
            await refresh.refresh();snapshot('initial');
            await good();snapshot('good');
            const goodAt=now;
            window.fetch=async()=>({ok:true,json:async()=>({ok:false})});
            now+=1000;await refresh.refresh();snapshot('one_failure');
            now=goodAt+(ageLimit+3)*1000;await refresh.refresh();snapshot('stale');
            const retained={...reading,read_error:'private socket timeout',error_at:now/1000};
            window.fetch=async()=>({ok:true,json:async()=>retained});
            await refresh.refresh();snapshot('retained');
            await good();snapshot('recovered');
            window.fetch=async()=>{throw new Error('proof fetch failure');};
            now+=(ageLimit+3)*1000;await refresh.refresh();snapshot('fetch_failure');
            await good();snapshot('final');
            return states;
          } finally { window.fetch=originalFetch;Date.now=originalNow;window.render=originalRender; }
        })()`);
        const states=Object.fromEntries(failures.map(state=>[state.name,state]));
        assert.equal(states.initial.state,'Failed');
        assert.equal(states.initial.reason,'The queue did not answer.');
        assert.match(states.retained.lastReading,/^Last reading: /);
        assert.equal(states.good.lastReading,'');
        for(const name of ['one_failure','stale','retained']) {
          assert.equal(states[name].cards,states.good.cards, name+' changes the good reading.');
          assert.equal(states[name].rows,states.good.rows);
          assert.ok(!states[name].ageHidden);
          assert.deepEqual(states[name].cardsVisible,states.good.cardsVisible,name+' changes card visibility.');
        }
        assert.equal(states.one_failure.state,'Failed');
        for(const name of ['stale','retained','fetch_failure']) {
          assert.equal(states[name].state,'Failed');
          assert.equal(states[name].age,'18 s ago');
          assert.equal(states[name].word,'Failed');
          assert.deepEqual(states[name].icons,['Failed']);
          assert.ok(states[name].timingsHidden);
          assert.equal(states[name].position,'sticky');
        }
        assert.equal(states.fetch_failure.reason,'proof fetch failure');
        for(const name of ['recovered','final']) {
          assert.equal(states[name].state,'Live');
          assert.ok(!states[name].ageHidden && states[name].reason==='');
        }
        const capture = async (name, selector, enabled = comparisonImages) => {
          if (!enabled) return;
          await evaluate(`document.querySelector(${JSON.stringify(selector)}).scrollIntoView({block:'center'})`);
          const clip=await evaluate(`(() => {
            const r=document.querySelector(${JSON.stringify(selector)}).getBoundingClientRect();
            return {x:Math.max(0,r.left+scrollX),y:r.top+scrollY,width:r.width,height:r.height,scale:1};
          })()`);
          await saveScreenshot(name,{captureBeyondViewport:true,clip},enabled);
        };
        if (cloudOwnerComparison) {
          await call('Emulation.setEmulatedMedia', {features:[{name:'prefers-color-scheme',value:'dark'}]});
          await call('Emulation.setDeviceMetricsOverride', {width:1600,height:1200,deviceScaleFactor:1,mobile:false});
          for (const version of ['before','after']) {
            const reading=structuredClone(readings.step_owners);
            reading.walk=reading.walk.filter(row=>row.kind==='cloud');
            reading.waiters=reading.waiters.filter(row=>row.kind==='cloud');
            assert.equal(reading.walk.length,1);
            assert.equal(reading.waiters.length,1);
            if(version==='before') for(const row of [...reading.walk,...reading.waiters]) {
              row.name='nextest';row.unit='owner not recorded';row.showrunner='owner not recorded';
            }
            await show(reading);
            const row=await evaluate(`(() => {
              const chart=document.querySelector('.wrow[data-run="' + proofRun(0) + '"]');
              const table=document.querySelector('tr[data-tip="' + proofTip('row', 0) + '"]');
              return {name:chart.querySelector('.name').textContent,
                small:chart.querySelector('.owner').textContent,
                step:table.querySelector('.step').textContent,
                machine:table.querySelector('td.machine .machine')?.dataset.machine};
            })()`);
            assert.equal(row.machine,'aws');
            assert.equal(row.name,version==='before'?'nextest':'research');
            assert.equal(row.step,version==='before'?'':'nextest');
            if(version==='after') assert.equal(row.small,'hana');
            await capture(version+'-aws-row','#walk');
            await evaluate(`showTip(proofTip('row', 0),180,160)`);
            const tooltip=await evaluate(`document.querySelector('#tip').innerText`);
            if(version==='after') {
              assert.match(tooltip,/^research · nextest\n/);
              assert.match(tooltip,/\nShowrunner\nhana\n/);
            } else assert.doesNotMatch(tooltip,/not recorded/,'The hover shows an owner that is not recorded.');
            await capture(version+'-aws-tooltip','#tip');
            if (comparisonImages) comparisons.push({version,...row,tooltip});
          }
        }
        if (ownersComparison) {
          assert.ok(beforePage, 'The owner comparison needs the previous page.');
          await call('Emulation.setEmulatedMedia', {features:[{name:'prefers-color-scheme',value:'dark'}]});
          await call('Emulation.setDeviceMetricsOverride', {width:1600,height:1200,deviceScaleFactor:1,mobile:false});
          for (const version of ['before','after']) {
            await navigate(version==='before' ? 'before.html' : 'memory_live.html');
            const reading=structuredClone(readings.step_ci);
            const mac=reading.walk.find(row=>row.kind==='mac-build');
            if(version==='before') {
              mac.name='hana nextest';mac.unit='—';mac.showrunner='—';delete mac.ci_label;
              for(const row of [...reading.walk,...reading.waiters]) if(row.kind==='cloud') row.name='nextest';
            }
            await show(reading);
            const state=await evaluate(`(() => {
              const index=latest.walk.findIndex(row=>row.kind==='mac-build');
              const chart=document.querySelector('.wrow[data-run="'+proofRun(index)+'"]');
              const headers=[...document.querySelectorAll('.walk-table thead th:not(.row-action, .kill)')].map(${headerName});
              const waiting=[...document.querySelectorAll('.walk-table tr.queue-head th:not(.row-action, .kill)')]
                .map(cell=>cell.matches('.machine') ? cell.getAttribute('aria-label') : cell.textContent);
              const spacings=[...document.querySelectorAll('.walk-table thead th,.walk-table tr.queue-head th')]
                .filter(cell=>getComputedStyle(cell).display!=='none' && cell.nextElementSibling &&
                  !cell.nextElementSibling.matches('.action-spacer,.row-action,.kill'))
                .map(cell=>parseFloat(getComputedStyle(cell).paddingRight));
              const queued=document.querySelector('.wrow.wait[data-tip="' + proofTip('wait', 0) + '"]');
              return {index,name:chart.querySelector('.name').textContent,small:chart.querySelector('.owner').textContent,
                step:document.querySelector('tr[data-tip="' + proofTip('row', index) + '"] .step')?.textContent,
                waitingStep:document.querySelector('tr[data-tip="' + proofTip('wait', 0) + '"] .step')?.textContent,
                headers,waiting,spacings,
                tip:tooltipHtml(proofTip('row',index),latest)};
            })()`);
            if(version==='after') {
              assert.equal(state.name,'CI nextest');
              assert.equal(state.step,'');
              assert.equal(state.waitingStep,'');
              assert.equal(state.small,'hana');
              assert.deepEqual(state.headers, runningHeaders);
              assert.deepEqual(state.waiting, queuedHeaders);
              assert.ok(state.spacings.every(gap=>gap===12), JSON.stringify(state.spacings));
              assert.ok(state.tip.includes('CI') && state.tip.includes('hana-mac-1'));
            }
            await capture(version+'-running-queued','#walk');
            await capture(version+'-table-columns','.walk-table');
            await capture(version+'-mac-ci','.wrow[data-tip="'+proofTip('row',state.index)+'"]');
            await evaluate(`showTip(proofTip('row',${state.index}),700,420)`);
            if(version==='after') {
              const ciTip=await evaluate(`document.querySelector('#tip').textContent`);
              assert.match(ciTip,/hana CI/);
            }
            await capture(version+'-mac-ci-tooltip','#tip');
            const owners=structuredClone(readings.step_owners);
            if(version==='before') owners.walk.find(row=>row.kind==='mac-build').name='hana nextest';
            await show(owners);
            const key=await evaluate(`proofTip('row',latest.walk.findIndex(row=>row.kind==='mac-build'))`);
            await evaluate(`showTip(${JSON.stringify(key)},700,420)`);
            if(version==='after') {
              const tips=await evaluate(`[...latest.walk.map((row,index)=>proofTip('row',index)),...latest.waiters.map((row,index)=>proofTip('wait',index))].map(key=>tooltipHtml(key,latest))`);
              for(const tip of tips) {
                assert.match(tip,/<dl class="identity"><dt>showrunner<\/dt><dd class="colon" aria-hidden="true">:<\/dd><dd>hana<\/dd><dt>unit<\/dt><dd class="colon" aria-hidden="true">:<\/dd><dd>research<\/dd>/);
              }
              const allTips=await evaluate(`(() => {
                const keys=[...new Set([...document.querySelectorAll('[data-tip]')].map(node=>node.dataset.tip))];
                return keys.map(key=>({key,html:tooltipHtml(key,latest)}));
              })()`);
              for(const tip of allTips) assert.ok(/showrunner/i.test(tip.html) && /unit/i.test(tip.html) || /CI/.test(tip.html), tip.key);
              const nativeTips=await evaluate(`[...document.querySelectorAll('[title],svg title')].map(node=>node.localName==='title'?node.textContent:node.getAttribute('title'))`);
              assert.ok(nativeTips.length>0);
              for(const tip of nativeTips) {assert.match(tip,/Showrunner/);assert.match(tip,/Unit/);}
              const swap=await evaluate(`tooltipHtml('swap:'+latest.swap_by.findIndex(row=>row.unit==='research'),latest)`);
              assert.match(swap,/hana/);assert.match(swap,/research/);
            }
            await capture(version+'-owner-tooltip','#tip');
            if (comparisonImages) comparisons.push({version,...state});
          }
          await call('Emulation.setDeviceMetricsOverride',{width:600,height:1200,deviceScaleFactor:1,mobile:false});
          await show(readings.step_ci);
          await capture('after-narrow-owner-ci','#walk');
          const live=await readFile(join(folder,'live-mac-ci.json'),'utf8').then(JSON.parse).catch(error=>{
            if(error.code==='ENOENT') return {row:null};
            throw error;
          });
          if(live.row) {
            const reading=structuredClone(readings.step_ci);
            reading.walk=[live.row];reading.waiters=[];
            await call('Emulation.setDeviceMetricsOverride',{width:1600,height:1200,deviceScaleFactor:1,mobile:false});
            await show(reading);
            const displayed=await evaluate(`({pid:latest.walk[0].pid,
              name:document.querySelector('.wrow[data-run="' + proofRun(0) + '"] .name').textContent,
              small:document.querySelector('.wrow[data-run="' + proofRun(0) + '"] .owner').textContent,
              step:document.querySelector('tr[data-tip="' + proofTip('row', 0) + '"] .step').textContent,
              tooltip:tooltipHtml(proofTip('row', 0),latest)})`);
            assert.match(displayed.name,/^CI /);assert.equal(displayed.small,live.row.showrunner);
            assert.equal(displayed.step,'');assert.match(displayed.tooltip,/hana CI/);
            await writeFile(join(folder,'live-mac-ci-page.json'),JSON.stringify(displayed,null,2));
            await capture('live-mac-ci','#walk');
            await evaluate(`showTip(proofTip('row', 0),700,420)`);
            await capture('live-mac-ci-tooltip','#tip');
            console.log('LIVE_MAC_CI:',JSON.stringify(displayed));
          }
        }
        if (stepNamesComparison) {
          await call('Emulation.setEmulatedMedia', {features:[{name:'prefers-color-scheme',value:'dark'}]});
          await call('Emulation.setDeviceMetricsOverride', {width:1400,height:1200,deviceScaleFactor:1,mobile:false});
          await navigate('memory_live.html');
          for (const version of ['before','after']) {
            await show(readings['owner_names_'+version]);
            const names = await evaluate(`(() => {
              const rows = [...document.querySelectorAll('.walk-chart .wrow')];
              return {running:rows.filter(row=>row.dataset.tip?.startsWith('row:')).map(row=>row.querySelector('.name').textContent),
                waiting:rows.filter(row=>row.dataset.tip?.startsWith('wait:')).map(row=>row.querySelector('.name').textContent)};
            })()`);
            const expected = version === 'before' ? ['test affected','gate'] : ['panes test affected','showrunner gate'];
            assert.deepEqual(names.running,expected);
            assert.deepEqual(names.waiting,expected);
            await capture(version+'-running-step-names','#walk');
            if (comparisonImages) comparisons.push({version,...names});
          }
          await show(readings.caller_selection);
          const work = await evaluate(`(() => {
            const rows = [];
            for (const [kind, data] of [['row', latest.walk], ['wait', latest.waiters]]) {
              for (const row of data) {
                const key = kind + ':' + row.key;
                const cell = document.querySelector('tr[data-tip="' + key + '"] .step');
                const chart = document.querySelector('.wrow[data-tip="' + key + '"]');
                const hover = document.createElement('div');
                hover.innerHTML = tooltipHtml(key, latest);
                rows.push([row.pid, cell.textContent, chart.querySelector('.name').textContent,
                  chart.querySelector('.owner').textContent, hover.querySelector('dt.title').textContent]);
              }
            }
            return {reserved:latest.reserved, rows};
          })()`);
          assert.equal(work.reserved, 11);
          assert.deepEqual(work.rows, [
            [700001, 'nextest', 'fixture unit', 'fixture showrunner', 'recorded cloud'],
            [50, '', 'hana CI: nextest', '', 'hana CI'],
            [301, '', 'held caller', '', 'held caller'],
            [302, '', 'unregistered session', '', 'unregistered session'],
            [304, '', 'hana: nextest', '', 'hana: nextest'],
            [200, '', 'fixture unit', 'fixture showrunner', 'recorded local'],
            [700002, 'nextest', 'fixture unit', 'fixture showrunner', 'recorded cloud'],
            [303, 'nextest', 'fixture unit', 'fixture showrunner', 'recorded slot'],
          ]);
          await capture('resolved-work-names','#walk');
          comparisons.push({version:'caller-selection',...work});
        }
        if (consoleComparison) {
          assert.ok(beforePage,'The console comparison needs the previous page.');
          await call('Emulation.setEmulatedMedia', {features:[{name:'prefers-color-scheme',value:'dark'}]});
          await call('Emulation.setDeviceMetricsOverride', {width:1400,height:1200,deviceScaleFactor:1,mobile:false});
          for (const version of ['before','after']) {
            await navigate(version==='before'?'before.html':'memory_live.html');
            await show(base);
            const state=await evaluate(`(() => ({
              title:document.title,heading:document.querySelector('h1').textContent,
              navigation:document.querySelectorAll('nav').length,
              outbound:[...document.querySelectorAll('a[href]')].filter(a=>!a.getAttribute('href').startsWith('#'))
                .map(a=>({href:a.getAttribute('href'),target:a.target}))
            }))()`);
            if(version==='after') {
              assert.equal(state.title,'Builds');
              assert.equal(state.heading,'Builds');
              assert.equal(state.navigation,0);
              for(const link of state.outbound) assert.equal(link.target,'_top');
            } else {
              assert.equal(state.heading,'Build memory on natedev');
            }
            const clip=await evaluate(`(() => {
              const status=document.querySelector(${JSON.stringify(version==='before'?'.status':'[data-page-status]')}).getBoundingClientRect();
              return {x:0,y:0,width:innerWidth,height:Math.ceil(status.bottom+16),scale:1};
            })()`);
            const shot=await call('Page.captureScreenshot',{format:'png',captureBeyondViewport:true,clip});
            await writeFile(join(folder,`${version}-dark-title.png`),Buffer.from(shot.data,'base64'));
            if (comparisonImages) comparisons.push({version,...state});
          }
        }
        if (queuedComparison) {
          assert.ok(beforePage, 'The queued comparison needs the previous page.');
          const reading = readings.queued_none;
          const title = 'Queued, in order of submission';
          for (const theme of ['light','dark']) {
            await call('Emulation.setEmulatedMedia', {features:[{name:'prefers-color-scheme',value:theme}]});
            for (const width of [1400,900,390]) {
              await call('Emulation.setDeviceMetricsOverride', {width,height:1200,deviceScaleFactor:1,mobile:false});
              await navigate('before.html');
              await show(reading);
              if (width===1400) await capture(`before-${theme}-queued`,'#walk');
              await navigate('memory_live.html');
              await show(reading);
              const state=await evaluate(`(() => {
                const walk=document.querySelector('#walk');
                const heading=walk.querySelector('.walk-chart .queue-title');
                const header=heading.parentElement;
                const columns=walk.querySelector('.walk-table tr.queue-head');
                const rows=[...walk.querySelectorAll('.walk-table tr[data-tip]')];
                const middle=element=>{const box=element.getBoundingClientRect(); return (box.top+box.bottom)/2;};
                const running=getComputedStyle(document.querySelector('#walk-title'));
                const free=header.querySelector('.free-amount'),bar=header.querySelector('.roomb').getBoundingClientRect();
                const amount=free.getBoundingClientRect();
                return {title:heading.textContent,
                  amountOffset:free.classList.contains('in-bar') ? [(amount.left+amount.right-bar.left-bar.right)/2,
                    (amount.top+amount.bottom-bar.top-bar.bottom)/2] : null,font:getComputedStyle(heading).font,
                  lines:walk.classList.contains('free-below-title') ? 2 : 1,
                  centers:[(middle(heading)+middle(header.querySelector('.track')))/2,middle(columns.querySelector('.step'))]
                    .map(center=>center-middle(header)),
                  hover:tipText(heading.dataset.tip,latest).join('\\n'),
                  headers:[...columns.querySelectorAll('th:not(.row-action, .kill)')].map(${headerName}),
                  free:header.querySelector('.free-amount')?.textContent,
                  freeBarWidth:header.querySelector('.roomb')?.getBoundingClientRect().width,
                  headerHeight:header.getBoundingClientRect().height,
                  columnsHeight:columns.getBoundingClientRect().height,
                  headerOffset:header.getBoundingClientRect().top-columns.getBoundingClientRect().top,
                  nextGap:header.nextElementSibling.getBoundingClientRect().top-header.getBoundingClientRect().bottom,
                  extraRow:!!walk.querySelector('.wrow.room, tr.room, tr.queue-title'),
                  runningFont:running.font.replace(running.lineHeight,'20px'),
                  aligned:rows.every(row=>{
                    const chart=walk.querySelector('.wrow[data-tip="'+row.dataset.tip+'"]');
                    return chart && Math.abs(row.getBoundingClientRect().top-chart.getBoundingClientRect().top)<=1;
                  }),beside:walk.classList.contains('beside')};
              })()`);
              assert.equal(state.title,`${title} (${reading.waiters.length})`);
              assert.ok(state.hover.startsWith('Queued  ' + reading.waiters.length + '\n'));
              assert.match(state.hover,/Order  submission order/);
              assert.deepEqual(state.headers,queuedHeaders);
              assert.match(state.free,/^Free .*GiB$/);
              assert.ok(state.freeBarWidth>0,'The Waiting header has no Free bar.');
              assert.deepEqual(state.font,state.runningFont);
              // nate, List 1165: the title and the Free bar, on one or two lines, and the column names are centered in the band.
              assert.equal(state.headerHeight,state.lines===2 ? 60 : 44);
              assert.equal(state.headerHeight,state.columnsHeight);
              assert.ok(state.centers.every(offset=>Math.abs(offset)<=1),JSON.stringify(state.centers));
              if (state.amountOffset) assert.ok(state.amountOffset.every(offset=>Math.abs(offset)<=1),JSON.stringify(state.amountOffset));
              assert.equal(state.nextGap,0);
              assert.equal(state.extraRow,false);
              if(state.beside) {
                assert.equal(state.aligned,true);
                assert.ok(Math.abs(state.headerOffset)<=1,'The title and columns use different rows.');
              }
              if (comparisonImages) comparisons.push({theme,width,name:'queued_none',...state});
              if (width===1400) await capture(`after-${theme}-queued`,'#walk');
            }
          }
        }
        if (blocksComparison) {
          assert.ok(beforePage, 'The block comparison needs the previous page.');
          const blockReason='research P16 Hana palette Command-shortcut shots (kept binary, no cargo)';
          const blockLine='natedev or mac';
          const blocked=structuredClone(readings.spacing);
          Object.assign(blocked,{room:1.0,pressure:'some stall above its limit',psi:{some:31.0,full:6.2},
            mac_idle_alert:'MAC IDLE 8 min: 1 steps wait for the Mac. Blocked by research since 15:32 ('+blockReason
              +'); /build:mac unblock clears it.',
            targets:[
              {target:'mac',state:'Blocked',reason:blockReason,holder:'research',unit:'research',showrunner:'hana',
               since:'since 15:32 EST',until:'awaiting unblock; requested expiry was 16:30 EST'},
              {target:'natedev',state:'Held',reason:'disk walk of ~/.local/state',holder:'report',unit:'report',showrunner:'builds',
               since:'since 15:20 EST',until:'expected release 16:00 EST'},
              {target:'natedev',state:'Held',reason:'cargo sweep of the shared target folder',holder:'cables',unit:'cables',
               showrunner:'builds',since:'start not recorded',until:'until released'}]});
          blocked.waiters[0].runs_on='natedev or mac';
          const after=structuredClone(blocked);
          after.mac_idle_alert='';
          const contrast=`(() => {
            const channel=value=>{value/=255;return value<=0.03928?value/12.92:((value+0.055)/1.055)**2.4;};
            const luminance=text=>{const [r,g,b]=text.match(/\\d+(\\.\\d+)?/g).map(Number);
              return 0.2126*channel(r)+0.7152*channel(g)+0.0722*channel(b);};
            const state=document.querySelector('.target-state');
            const ground=getComputedStyle(state.closest('.card')).backgroundColor;
            const [high,low]=[luminance(getComputedStyle(state).color),luminance(ground)].sort((a,b)=>b-a);
            return (high+0.05)/(low+0.05);
          })()`;
          for (const theme of ['light','dark']) {
            await call('Emulation.setEmulatedMedia', {features:[{name:'prefers-color-scheme',value:theme}]});
            for (const version of ['before','after']) {
              await call('Emulation.setDeviceMetricsOverride',{width:1400,height:1200,deviceScaleFactor:1,mobile:false});
              await navigate(version==='before'?'before.html':'memory_live.html');
              await show(version==='before'?blocked:after);
              const state=await evaluate(`(() => {
                const alert=document.querySelector('#mac-idle-alert');
                const targets=document.querySelector('#targets');
                const memory=document.querySelector('#room').closest('.card');
                return {alert:alert.hidden?'':alert.textContent,
                  targets:targets?targets.hidden?'hidden':targets.innerText:'absent',
                  rows:targets?[...targets.querySelectorAll('.target-row')].map(row=>row.innerText):[],
                  bottom:memory.getBoundingClientRect().bottom+scrollY};
              })()`);
              if(version==='after') {
                assert.equal(state.alert,'');
                assert.equal(state.rows.length,3);
                assert.match(state.rows[0],/mac[\s\S]*Blocked[\s\S]*Unit research · Showrunner hana/);
                assert.match(state.rows[2],/Start not recorded/);
                assert.ok(!/idle/i.test(state.targets),'The block card says idle.');
                const ratio=await evaluate(contrast);
                assert.ok(ratio>=4.5,'The state label contrast is '+ratio+' in '+theme+'.');
                state.contrast=ratio;
              } else assert.match(state.alert,/^MAC IDLE 8 min/);
              assert.equal(await evaluate(`document.querySelector('#pill-t').textContent`),'pressure: queue holds');
              await evaluate('scrollTo(0,0)');
              const shot=await call('Page.captureScreenshot',{format:'png',captureBeyondViewport:true,
                clip:{x:0,y:0,width:1400,height:Math.ceil(state.bottom)+16,scale:1}});
              await writeFile(join(folder,`${version}-${theme}-blocks.png`),Buffer.from(shot.data,'base64'));
              await evaluate(`showTip(proofTip('wait', 0),700,420)`);
              const tooltip=await evaluate(`document.querySelector('#tip').innerText`);
              if(version==='after') assert.ok(tooltip.includes(blockLine),tooltip);
              else assert.ok(!tooltip.includes('Mac:'),tooltip);
              await capture(`${version}-${theme}-waiter-tooltip`,'#tip');
              if (comparisonImages) comparisons.push({version,theme,...state,tooltip});
            }
            await call('Emulation.setDeviceMetricsOverride',{width:390,height:1200,deviceScaleFactor:1,mobile:false});
            await navigate('memory_live.html');
            await show(after);
            const narrow=await evaluate(`(() => {
              const rows=[...document.querySelectorAll('.target-row')].map(row=>{
                const top=selector=>row.querySelector(selector).getBoundingClientRect().top;
                return {owner:top('.target-owner'),since:top('.target-since'),until:top('.target-until'),
                  reason:top('.target-reason')};
              });
              return {rows};
            })()`);
            for(const row of narrow.rows) assert.ok(row.reason<row.owner && row.owner<row.since && row.since<row.until,
              'The narrow row order is wrong: '+JSON.stringify(row));
            await capture(`after-${theme}-narrow-targets`,'#targets');
            if (comparisonImages) comparisons.push({version:'after',theme,width:390,...narrow});
          }
          await call('Emulation.setEmulatedMedia', {features:[{name:'prefers-color-scheme',value:'dark'}]});
          await call('Emulation.setDeviceMetricsOverride',{width:1400,height:1200,deviceScaleFactor:1,mobile:false});
          const lines=['natedev or mac','natedev','natedev (Mac state unknown)'];
          for (const [index,line] of lines.entries()) {
            const reading=structuredClone(after);
            reading.waiters[0].runs_on=line;
            await show(reading);
            await evaluate(`showTip(proofTip('wait', 0),700,420)`);
            const tooltip=await evaluate(`document.querySelector('#tip').innerText`);
            assert.ok(tooltip.includes(line),tooltip);
            await capture(`after-mac-line-${index+1}`,'#tip');
            if (comparisonImages) comparisons.push({line,tooltip});
          }
        }
        if (waitTipComparison) {
          assert.ok(beforePage, 'The wait hover comparison needs the previous page.');
          await call('Emulation.setDeviceMetricsOverride',{width:1400,height:1200,deviceScaleFactor:1,mobile:false});
          const owner={name:'hana nextest',showrunner:'hana',unit:'research',runner:'unit director',worker:'',detail:'research',
            pid:4242,need:16.3,since:fixtureTime-16*60,reason:'free memory',fits:false};
          const note='Other programs have 9.8 GiB of memory in swap. It comes back into RAM when they run, so the queue holds RAM for it.';
          const oldRoom={rows:[{label:'free RAM',gib:28.4},{label:'− safety net',gib:3.0},
            {label:'− swap coming back',gib:9.8},{label:'− build reserved',gib:8.5},
            {label:'= free',gib:7.1},{label:'needs',gib:16.3}],note};
          const room={unavailable:'',
            rows:[{label:'Queue cap',gib:17.1},{label:'− Builds',gib:1.5},{label:'− Build reserved',gib:8.5},
            {label:'= Free for builds',gib:7.1}]};
          const behind={...owner,name:'trunk nextest',unit:'trunk',detail:'trunk',pid:4243,need:2.0,
            reason:'behind #1: the first step in line gets memory first',runs_on:'natedev or mac'};
          const head={...owner,place:1,first_in_line:true,why:'only 7.1 GiB is free for builds. It starts when 16.3 GiB is free.'};
          const second={...behind,place:2,why:'it is behind the first build in line, which gets memory first.'};
          const cloud=structuredClone(readings.cloud.waiters.find(row=>row.kind==='cloud')||readings.step_owners.waiters.find(row=>row.kind==='cloud'));
          Object.assign(cloud,{since:fixtureTime-3*60,name:'claude gate',unit:'builds',reason:'waits for a cloud slot: 9 of 9 in use',
            runs_on:'AWS (natedev only when AWS cannot start the gate)'});
          const cases=[['before','before.html',[{...owner,runs_on:'natedev',head_room:oldRoom},behind,cloud]],
            ['after','memory_live.html',[{...head,runs_on:'natedev',head_room:room},second,cloud]]];
          for (const theme of ['light','dark']) {
            await call('Emulation.setEmulatedMedia', {features:[{name:'prefers-color-scheme',value:theme}]});
            for (const [version,path,waiters] of cases) {
              await navigate(path);
              await show({...structuredClone(readings.spacing),waiters});
              for (const index of waiters.keys()) {
                await evaluate(`showTip(proofTip('wait',${index}),700,420)`);
                const tooltip=await evaluate(`document.querySelector('#tip').innerText`);
                if (version==='after') {
                  assert.ok(!tooltip.includes('Head'),tooltip);
                  assert.ok(index<2 ? tooltip.includes('Why it waits: ') : /\nreason\s/.test(tooltip),tooltip);
                  assert.ok(tooltip.includes('can run on'),tooltip);
                  assert.equal(tooltip.includes('= Free for builds'),index===0,tooltip);
                  assert.ok(!tooltip.includes('outside the cap'),tooltip);
                  assert.ok(!/needs\s/.test(tooltip),tooltip);
                }
                await capture(`${version}-${theme}-wait-${index+1}`,'#tip');
                if (comparisonImages) comparisons.push({version,theme,index,tooltip});
              }
            }
          }
        }
        if (identityComparison) {
          assert.ok(beforePage, 'The identity comparison needs the previous page.');
          await call('Emulation.setEmulatedMedia', {features:[{name:'prefers-color-scheme',value:'dark'}]});
          await call('Emulation.setDeviceMetricsOverride',{width:1400,height:1200,deviceScaleFactor:1,mobile:false});
          const reading=structuredClone(readings.step_owners);
          const mac=reading.walk.findIndex(row=>row.kind==='mac-build');
          const local=reading.walk.findIndex(row=>!row.kind);
          assert.ok(mac>=0 && local>=0 && reading.waiters.length>0);
          Object.assign(reading.walk[mac],{name:'hana nextest',showrunner:'hana',unit:'research',runner:'worker',worker:'impl2',
            used:9.7,started_at:reading.read_at-13*60,read_at:reading.read_at,stage:{kind:'MacTesting'},
            progress:{kind:'RowProgress',phase:'testing',done:891,total:894,percent:100*891/894,unit:'units'}});
          Object.assign(reading.walk[local],{name:'builds gate',showrunner:'builds',unit:'—',runner:'showrunner',worker:''});
          Object.assign(reading.waiters[0],{name:'report nextest',showrunner:'builds',unit:'report',runner:'unit director',worker:''});
          // A colon is its own cell on the after page; the before page draws it after the label.
          const identity=key=>evaluate(`(() => {
            showTip(${JSON.stringify(key)},700,420);
            const tip=document.querySelector('#tip');
            const block=tip.querySelector('.identity');
            const colonLeft=cell=>{
              const colon=cell.nextElementSibling;
              if(colon?.classList.contains('colon')) return colon.getBoundingClientRect().left;
              const style=getComputedStyle(cell,'::after');
              const probe=document.createElement('span');
              probe.textContent=':';
              probe.style.font=style.font;
              document.body.append(probe);
              const width=probe.getBoundingClientRect().width;
              probe.remove();
              return cell.getBoundingClientRect().right-width;
            };
            return {text:tip.innerText,fields:block?[...block.querySelectorAll('dt')].map(cell=>[cell.textContent,
              (cell.nextElementSibling?.classList.contains('colon')?cell.nextElementSibling.nextElementSibling:cell.nextElementSibling).textContent,
              colonLeft(cell)]):[],
              first:tip.children[1]?.className||''};
          })()`);
          const lefts=state=>[...new Set(state.fields.map(([, , left])=>left.toFixed(2)))];
          for (const [key,name,expected] of [
            [proofTip('row',mac,reading),'mac-row',[['showrunner','hana'],['unit','research'],['worker','impl2']]],
            [proofTip('wait',0,reading),'queued-row',[['showrunner','builds'],['unit','report'],['worker','this run is from the unit director']]]]) {
            for (const version of ['before','after']) {
              await navigate(version==='before'?'before.html':'memory_live.html');
              await show(reading);
              const state=await identity(key);
              assert.equal(state.first,'identity');
              assert.deepEqual(state.fields.map(([field,value])=>[field,value]),expected);
              if(version==='after') assert.equal(lefts(state).length,1,`The colons do not align: ${lefts(state)}`);
              await capture(`${version}-colons-${name}`,'#tip');
              if (comparisonImages) comparisons.push({version,row:name,colonLefts:lefts(state),...state});
            }
          }
          await navigate('memory_live.html');
          await show(reading);
          const showrunnerState=await identity(proofTip('row',local,reading));
          assert.deepEqual(showrunnerState.fields.map(([field,value])=>[field,value]),
            [['showrunner','builds'],['unit','this run is from the showrunner']]);
          assert.equal(lefts(showrunnerState).length,1);
        }
        if (beforePage && !queuedComparison && !consoleComparison && !ownersComparison && !blocksComparison && !identityComparison && !waitTipComparison && !macrouteComparison && !rowAskComparison) {
          const review = structuredClone(readings.spacing);
          review.head_text = 'Head: need 1.9 GiB > room 0.0 GiB (free 8.5 GiB − safety 3.0 GiB − 6.0 GiB swapped outside builds) · cloud 2 of 9 slots';
          const local = review.walk.find(row => row.queued);
          local.machine = 'natedev';
          const mac = structuredClone(readings.mac_three.walk.find(row => row.kind === 'mac-build'));
          Object.assign(mac, {name:'hana nextest',used:3.5,unit:'trunk',stage:{kind:'MacTestingCounter'},
            progress:{kind:'RowProgress',phase:'testing',unit:'units',done:722,total:727,percent:100*722/727}});
          const aws = structuredClone(readings.cloud.walk.find(row => row.kind === 'cloud'));
          Object.assign(aws, {machine:'aws',used:1.5});
          const ci = {name:'hana CI',ci:true,admitted:false,queued:false,used:0.125,reserved:0,counted:0,
            started_at:fixtureTime-60,unit:'hana CI',machine:'natedev',pid:701,vcpus:32,
            progress:{kind:'NoProgress',reason:'no counter'}};
          review.walk = [local, mac, aws, ci];
          review.waiters = [{...review.waiters[0],name:'CI doctests',unit:'',showrunner:'',
            ci_label:'hana CI · fixture-runner · doctests',detail:'',reason:'free memory',place:1,
            why:'only 0.0 GiB is free for builds. It starts when 1.9 GiB is free.',
            head_text:review.head_text,first_in_line:true,
            head_room:{unavailable:'',
              rows:[{label:'Queue cap',gib:0.0},{label:'− Builds',gib:0.0},{label:'− Build reserved',gib:0.0},
              {label:'= Free for builds',gib:0.0}],note:''}}];
          review.ci_ram = 0.125;
          review.taken = review.cap - review.room;
          for (const theme of ['light','dark']) {
            await call('Emulation.setEmulatedMedia', {features:[{name:'prefers-color-scheme',value:theme}]});
            for (const version of ['before','after']) {
              await call('Emulation.setDeviceMetricsOverride', {width:1800,height:1200,deviceScaleFactor:1,mobile:false});
              await navigate(version === 'before' ? 'before.html' : 'memory_live.html');
              await show(review);
              const comparison = await evaluate(`(() => {
                const table=document.querySelector('.walk-table');
                const mac=document.querySelector('.wrow[data-run="' + proofRun(1) + '"]');
                const macBar=mac.querySelector('.seg-remote,.seg-used');
                const awsBar=document.querySelector('.wrow[data-run="' + proofRun(2) + '"] .seg-remote');
                return {headers:[...table.querySelectorAll('thead th:not(.row-action, .kill)')].map(${headerName}),
                  done:table.querySelector('tr[data-tip="' + proofTip('row', 1) + '"] .done')?.textContent,
                  underBar:!!mac.querySelector('.progress-amount'),
                  remoteColor:getComputedStyle(macBar).backgroundColor,
                  awsColor:awsBar?getComputedStyle(awsBar).backgroundColor:null,
                  localColor:getComputedStyle(document.querySelector('.wrow[data-run="' + proofRun(0) + '"] .seg-used')).backgroundColor,
                  machineColors:[...table.querySelectorAll('tr[data-tip^="row:"] td.machine .machine')].map(icon=>getComputedStyle(icon).color),
                  ciVisible:!!table.querySelector('tr[data-tip="' + proofTip('row', 3) + '"]'),
                  waiting:table.querySelector('tr[data-tip="' + proofTip('wait', 0) + '"] .step')?.textContent,
                  waitingOwner:document.querySelector('.wrow[data-tip="' + proofTip('wait', 0) + '"] .owner')?.textContent};
              })()`);
              if(version==='after') {
                assert.deepEqual(comparison.headers.slice(0,2),['Stage','Done']);
                assert.equal(comparison.done,'99.3%');
                assert.equal(comparison.underBar,false);
                assert.notEqual(comparison.remoteColor,comparison.localColor);
                assert.equal(comparison.remoteColor,comparison.awsColor);
                const rgb = hex => 'rgb('+hex.slice(1).match(/../g).map(part=>parseInt(part,16)).join(', ')+')';
                // The user, 11-30 (List 893): the remote bar is the configured color at 35% opacity.
                const dim = comparison.remoteColor.match(/^color\(srgb ([\d.]+) ([\d.]+) ([\d.]+) \/ ([\d.]+)\)$/);
                assert.ok(dim, comparison.remoteColor);
                const configured = review.colors[theme].remote_memory.slice(1).match(/../g).map(part => parseInt(part, 16));
                dim.slice(1, 4).forEach((channel, index) => assert.ok(Math.abs(Number(channel) * 255 - configured[index]) < 0.5, comparison.remoteColor));
                assert.equal(Number(dim[4]), 0.35);
                assert.deepEqual(comparison.machineColors,['natedev','mac','aws'].map(machine=>rgb(review.colors[theme].machines[machine])));
                assert.equal(new Set(comparison.machineColors).size,3);
                assert.equal(comparison.ciVisible,false);
                assert.equal(comparison.waiting,'');
                assert.equal(comparison.waitingOwner,'');
              } else {
                assert.equal(comparison.ciVisible,true);
                assert.equal(comparison.underBar,true);
                assert.equal(comparison.remoteColor,comparison.localColor);
              }
              await capture(`${version}-${theme}-c1507-b`,'#walk');
              await capture(`${version}-${theme}-hanaci-row`,'#walk');
              await evaluate(`showTip(proofTip('row', 1),180,160)`);
              const note = await evaluate(`(() => {
                const tip=document.querySelector('#tip');
                const note=tip.querySelector('span');
                const fields=tip.querySelector('dl');
                return {last:tip.lastElementChild===note,nowrap:getComputedStyle(note).whiteSpace,
                  note:note.textContent,fieldsBottom:fields.getBoundingClientRect().bottom,noteTop:note.getBoundingClientRect().top};
              })()`);
              if(version==='after') {
                assert.equal(note.last,true);
                assert.equal(note.nowrap,'nowrap');
                assert.ok(note.noteTop>=note.fieldsBottom);
              }
              await capture(`${version}-${theme}-c1507-a`,'#tip');
              const responsive = [];
              if(version==='after') {
                for(const width of [1400,390]) {
                  await call('Emulation.setDeviceMetricsOverride', {width,height:1200,deviceScaleFactor:1,mobile:false});
                  await show(review);
                  const layout = await evaluate(`(() => {
                    const walk=document.querySelector('#walk'),card=walk.closest('.card');
                    return {tables:walk.querySelectorAll('table').length,
                      lists:card.querySelectorAll('#head-line,#wait-reasons').length,
                      layout:walk.classList.contains('beside')?'beside':'stacked',
                      head:tipText(proofTip('wait', 0),latest).join(' ')};
                  })()`);
                  assert.equal(layout.tables,1);
                  assert.equal(layout.lists,0);
                  assert.equal(layout.layout,'beside');
                  for(const value of ['= Free for builds','Why it waits: '])
                    assert.equal(layout.head.split(value).length-1,1);
                  responsive.push({width,...layout});
                }
              }
              if (comparisonImages) comparisons.push({version,theme,...comparison,note,responsive});
            }
          }
        }

        await call('Emulation.setEmulatedMedia', {features:[{name:'prefers-color-scheme',value:'dark'}]});
        await call('Emulation.setDeviceMetricsOverride',{width:1400,height:1100,deviceScaleFactor:1,mobile:false});
        for(const version of beforePage ? ['before','after'] : ['after']) {
          await navigate(version==='before' ? 'before.html' : 'memory_live.html');
          const reading=structuredClone(readings.macroute_running);
          const row=reading.walk.find(row=>row.kind==='mac-build');
          row.started_at = reading.read_at - 600;
          if(version==='before') row.name += ' · '+row.gate_label;
          await show(reading);
          const index=reading.walk.findIndex(row=>row.kind==='mac-build');
          await evaluate(`showTip(proofTip('row',${index}),700,420)`);
          const state=await evaluate(`(() => {
            const tip=document.querySelector('#tip');
            const head=tip.querySelector('dt.title');
            return {title:head.textContent,
              duration:head.nextElementSibling.textContent};
          })()`);
          if(version==='after') {
            assert.equal(state.title,'fps: nextest');
            assert.equal(state.duration,'running 10m');
          }
          await saveScreenshot(`macroute-${version}-running-desktop`);
          await capture(`macroute-${version}-running-tip`,'#tip');
          if (comparisonImages) comparisons.push({version,...state});
        }
        await navigate('memory_live.html');
        await show(readings.macroute);
        // nate, 12-16 (L2918): the machines show as icons, so the first row lists the natedev and mac icons.
        const routeLines = [
          ['natedev', 'mac'],
          'edits the tree',
          'direct cargo command'];
        const routeTips = [];
        for (const [index,line] of routeLines.entries()) {
          await evaluate(`showTip(proofTip('wait',${index}),700,420)`);
          const tip = await evaluate(`(() => {
            const node=document.querySelector('#tip');
            return {text:node.innerText,html:${comparisonImages} ? node.innerHTML : undefined,
              icons:[...node.querySelectorAll('dd [role=img]')].map(icon => icon.getAttribute('aria-label'))};
          })()`);
          if (Array.isArray(line)) assert.deepEqual(tip.icons.filter(name => line.includes(name)), line, tip.text);
          else assert.ok(tip.text.includes(line),tip.text);
          if(index>0) assert.ok(!tip.text.includes("Mac: no,"),tip.text);
          if (comparisonImages) routeTips.push(tip.html);
        }
        if (comparisonImages) {
          await evaluate(`(() => {
            document.querySelector('#tip').style.display='none';
            const panel=document.createElement('div');
            panel.style.cssText='position:fixed;left:24px;right:24px;top:250px;display:flex;align-items:flex-start;gap:18px;z-index:10000';
            for(const html of ${JSON.stringify(routeTips)}) {
              const tip=document.createElement('div');
              tip.id='tip';
              tip.className='on';
              tip.style.cssText='position:relative;left:auto;top:auto;opacity:1;flex:0 1 auto;min-width:0';
              tip.innerHTML=html;
              panel.append(tip);
            }
            document.body.append(panel);
          })()`);
          await saveScreenshot('macroute-dark-desktop');
        }
        if (comparisonImages) comparisons.push({routeLines});

        for (const theme of themes) {
          await call('Emulation.setEmulatedMedia',{features:[{name:'prefers-color-scheme',value:theme}]});
          for (const width of [...widths].reverse()) {
            await call('Emulation.setDeviceMetricsOverride',{width,height:1100,deviceScaleFactor:1,mobile:false});
            await navigate('memory_live.html');
            const review = await evaluate(`(() => {
              const fractional={...latest,read_at:220,cap:5.2,ram:{...latest.ram,
                build_tools_bytes:1.04*GIB,rust_analyzer_bytes:1.04*GIB,sccache_bytes:0,other_build_tools_bytes:0,
                queued_builds_bytes:1.04*GIB,ci_bytes:1.04*GIB,
                swap_covered_bytes:GIB,swap_target_bytes:2*GIB,swap_missing_bytes:GIB,build_covered_bytes:1.04*GIB,room_bytes:1.04*GIB},
                swap:{...latest.swap,window_seconds:0},
                walk:[{key:'fractional-run',name:'Codex servers',group:'codex',used:0.4,parts:[
                  {who:'codex',pid:123,started_at:100,gib:0.2},{who:'codex',pid:456,started_at:100,gib:0.2}]}],
                waiters:[{key:'fractional-wait',name:'fractional',first_in_line:true,need:1.06,free:1.04,head_room:{rows:[
                  {label:'Queue cap',gib:5.2},{label:'− Builds',gib:3.12},
                  {label:'− Build reserved',gib:1.04},{label:'= Free',gib:1.04}]}}]};
              window.renderReading(fractional);
              return {...Object.fromEntries(['g-builds','cap','room','swap','swap-pool:outside','walkhead','row:fractional-run','wait:fractional-wait']
                .map(key=>[key,tooltipRows(key,fractional)])),
                legend:Object.fromEntries(['builds','reserved','room'].map(key=>[key,document.querySelector('#v-cap-'+key).textContent]))};
            })()`);
            const amounts=rows=>Object.fromEntries(rows.map(row=>[row.label,row.value]));
            const builds=review['g-builds'].filter(row=>row.kind!=='caption');
            const [buildsTotal, ...buildsParts] = builds.map(row=>memoryTenths(row.value));
            assert.equal(buildsTotal,31);
            assert.deepEqual(buildsParts.sort(),[10,21]);
            const wait=amounts(review['wait:fractional-wait']);
            // The user, 11-30 (List 880): a waiting row's tooltip keeps Needs and shows no other memory terms.
            const waitMemory=['Queue cap','− Builds','− Build reserved','= Free','Free','− Held elsewhere','+ Released','Short by'];
            assert.ok(waitMemory.every(label=>!(label in wait)),JSON.stringify(wait));
            assert.match(wait.Needs,/^<?\d+\.\d GiB$/,JSON.stringify(wait));
            const cap=amounts(review.cap);
            assert.equal(cap.Builds,review.legend.builds);
            assert.equal(cap['+ Build reserved'],review.legend.reserved);
            assert.equal(cap['+ Free'],review.legend.room);
            for(const [label,capLabel] of [['Queue cap','Queue cap'],['− Builds','Builds'],
              ['− Build reserved','+ Build reserved'],['= Free','+ Free']]) assert.ok(!(label in wait) && capLabel in cap,label);
            for(const key of ['cap','room','wait:fractional-wait']) assert.ok(!review[key].some(row=>/Safety net|Swap coming back/.test(row.label)));
            assert.equal(review.swap.find(row=>row.kind==='caption').value,'RAM held for swap that comes back');
            const swap=amounts(review['swap-pool:outside']);
            assert.equal(swap['Swap coming back'],'1.0 GiB');
            assert.equal(swap.Target,'2.0 GiB');
            assert.ok(review['row:fractional-run'].some(row=>row.label==='codex · 123 · 2m'));
            assert.ok(review['row:fractional-run'].some(row=>row.label==='codex · 456 · 2m'));
            const reserveProof = await evaluate(`(() => {
              const cases=[];
              for(const [key,reserve] of [['reserved','build'],['safety','safety'],
                ['swap','swap'],['swap-pool:outside','swap']]) {
                for(const target of [2,3]) {
                  // Without a recorded basis, a Target row shows only when it differs from the title.
                  const reading={...latest,build_reserve:undefined,swap:{...latest.swap,outside_bytes:2*GIB,window_seconds:0},
                    ram:{...latest.ram,[reserve+'_covered_bytes']:2*GIB,
                      [reserve+'_target_bytes']:target*GIB,[reserve+'_missing_bytes']:(target-2)*GIB}};
                  cases.push({key,target,rows:tooltipRows(key,reading)});
                }
              }
              return cases;
            })()`);
            const basisProof = await evaluate(`(() => {
              const reading={...latest,
                build_reserve:{growth_bytes:5*GIB,share_percent:80,between_steps_bytes:GIB,unread_bytes:0},
                swap:{...latest.swap,reserve_share_percent:20,window_seconds:600,swap_in_window_bytes:10*GIB},
                ram:{...latest.ram,build_covered_bytes:5*GIB,build_target_bytes:5*GIB,build_missing_bytes:0,
                  swap_covered_bytes:2*GIB,swap_target_bytes:2*GIB,swap_missing_bytes:0}};
              return Object.fromEntries(['reserved','swap'].map(key=>[key,tooltipRows(key,reading)]));
            })()`);
            // With a recorded basis, each tooltip ends in its sum, also when the sum equals the title.
            assert.deepEqual(basisProof.reserved.filter(row=>row.kind!=='title'&&row.kind!=='caption')
              .map(row=>[row.label,row.value]),
              [['Room to grow','5.0 GiB'],['× Share held','80.0%'],['+ Between steps','1.0 GiB'],['= Target','5.0 GiB']]);
            assert.deepEqual(basisProof.swap.filter(row=>row.kind!=='title'&&row.kind!=='caption')
              .map(row=>[row.label,row.value]),
              [['Lookback','10m'],['Swap-in','10.0 GiB'],['× Share held','20.0%'],['= Target','2.0 GiB']]);
            for(const {key,target,rows} of reserveProof) {
              const title=rows.find(row=>row.kind==='title');
              const targetRow=rows.find(row=>row.label==='Target');
              assert.equal(title.value,'2.0 GiB',key);
              if(target===2) assert.equal(targetRow,undefined,key);
              else {
                assert.equal(targetRow.value,'3.0 GiB',key);
                assert.notEqual(targetRow.value,title.value,key);
              }
            }
            const leafProof = await evaluate(`(() => {
              const reading={...latest,cap:3.06,taken:2.04,build_reserve:undefined,ram:{...latest.ram,
                rust_analyzer_bytes:1.02*GIB,sccache_bytes:0,other_build_tools_bytes:0,
                build_tools_bytes:1.02*GIB,queued_builds_bytes:0,ci_bytes:0,
                build_covered_bytes:1.02*GIB,build_target_bytes:1.02*GIB,room_bytes:1.02*GIB,
                desktop_bytes:10*GIB,agents_bytes:0,programs:[],smaller_programs_bytes:0,other_programs_bytes:0,
                compressed_swap_bytes:0,kernel_structures_bytes:0,kernel_counters_bytes:0,kernel_bytes:0,
                cache_bytes:0,unattributed_bytes:-GIB,kernel_no_counter_bytes:0}};
              const ram=reading.ram;
              ram.available_bytes=ram.build_covered_bytes+ram.room_bytes+ram.safety_covered_bytes+ram.swap_covered_bytes;
              ram.total_bytes=ram.build_tools_bytes+ram.available_bytes+ram.desktop_bytes+ram.unattributed_bytes;
              window.renderReading(reading);
              const keys=['tools','g-builds','cap','taken','g-free','g-else','budget'];
              return {tips:Object.fromEntries(keys.map(key=>[key,tooltipRows(key,reading)])),
                legend:Object.fromEntries(['tools','g-builds','g-free','g-else','unattributed','cap']
                  .map(key=>[key,document.querySelector('#v-'+key).textContent]))};
            })()`);
            const tenths=memoryTenths;
            for(const [key,rows] of Object.entries(leafProof.tips)) {
              const values=rows.filter(row=>row.value.endsWith(' GiB')).map(row=>tenths(row.value));
              assert.equal(values[0], values.slice(1).reduce((sum,value)=>sum+value,0),key);
              if(key in leafProof.legend) assert.equal(rows[0].value,leafProof.legend[key]);
            }
            assert.equal(leafProof.tips.cap[0].value,'3.1 GiB');
            assert.equal(leafProof.tips.taken[0].value,'2.0 GiB');
            assert.equal(leafProof.tips['g-else'][0].value,'9.0 GiB');
            assert.equal(leafProof.legend.unattributed,'-1.0 GiB');
            assert.equal(leafProof.tips.tools[0].value,amounts(leafProof.tips['g-builds'])['Build tools']);
            if (comparisonImages) comparisons.push({leafRounding:true,theme,width,...leafProof});
            if (comparisonImages) comparisons.push({reviewFindings:true,theme,width,rows:review});
          }
        }

        const localReason = 'edits the merged checkout on natedev with mend and fmt, and the push goes from there';
        const legendReading={...structuredClone(base),cap:31,
          ram:JSON.parse(await readFile(join(folder,'legend_ram.json'),'utf8'))};
        for (const theme of themes) {
          await call('Emulation.setEmulatedMedia', {features:[{name:'prefers-color-scheme',value:theme}]});
          for (const width of [...widths].reverse()) {
            await call('Emulation.setDeviceMetricsOverride',{width,height:1100,deviceScaleFactor:1,mobile:false});
            await navigate('memory_live.html');
            for (const [kind,reading,key] of [
              ['waiting table',readings.head_memory,proofTip('wait',0,readings.head_memory)],
              ['waiting row',readings.macroute_reason,proofTip('wait',2,readings.macroute_reason)],
              ['running row',readings.step_owners,proofTip('row',0,readings.step_owners)],
              ['Mac row',readings.macroute_running,'row:'+readings.macroute_running.walk.find(row=>row.kind==='mac-build').key],
              ...(await evaluate('Object.keys(TIPS)')).map(key=>['legend or key',legendReading,key]),
              ...readings.step_owners.walk.map(row=>['chart row',readings.step_owners,'row:'+row.key]),
              ...readings.step_ci.walk.map(row=>['CI row',readings.step_ci,'row:'+row.key]),
              ...readings.cloud.walk.map(row=>['AWS row',readings.cloud,'row:'+row.key]),
              ...base.swap_by.map((row,index)=>['swap row',base,'swap:'+index]),
              ...['builds_ci','outside'].map(pool=>['swap pool',base,'swap-pool:'+pool])]) {
              await show(reading);
              const alignment=await evaluate(`(() => {
                showTip(${JSON.stringify(key)},${width/2},420);
                const tip=document.querySelector('#tip'), rect=tip.getBoundingClientRect();
                return {grids:tip.querySelectorAll('dl.tip').length,rows:tooltipRows(${JSON.stringify(key)},latest),
                  text:tipText(${JSON.stringify(key)},latest),
                  // nate, 12-16 (L2918): a cell with machine icons shows no words, so the text check skips it.
                  iconLabels:[...tip.querySelectorAll('dd')].filter(cell=>cell.querySelector('[role=img]')
                    && cell.previousElementSibling?.tagName==='DT').map(cell=>cell.previousElementSibling.textContent),
                  htmlText:[...tip.querySelectorAll('dd')].filter(cell=>!cell.querySelector('[role=img]')).map(cell=>cell.previousElementSibling?.tagName==='DT'?
                    (cell.previousElementSibling.textContent+'  '+cell.textContent).trimEnd():cell.textContent).join('\\n'),
                  values:[...tip.querySelectorAll('dd:not(.caption):not(.long)')].map(cell=>({
                  text:cell.textContent,align:getComputedStyle(cell).textAlign,
                  right:cell.getBoundingClientRect().right,group:cell.parentElement.className})),
                  labels:[...tip.querySelectorAll('dt')].map(cell=>({text:cell.textContent,
                    align:getComputedStyle(cell).textAlign})),
                  left:rect.left,right:rect.right};
              })()`);
              assert.equal(alignment.grids,1,`${kind} ${key}: more than one grid`);
              assert.equal(alignment.rows.filter(row=>row.kind==='title').length,1);
              assert.ok(!alignment.rows.some(row=>/:$/.test(row.label)||/[a-z]\.$/.test(row.value)),
                `${kind} ${key}: sentence punctuation`);
              assert.equal(alignment.htmlText,alignment.text.filter(Boolean).join('\n').split('\n')
                .filter(line=>!alignment.iconLabels.some(label=>line===label||line.startsWith(label+'  '))).join('\n'));
              for(const row of alignment.rows) if(row.kind==='caption') assert.ok(row.value.length<=44);
              assert.equal(new Set(alignment.rows.map(row=>row.label+'  '+row.value)).size,alignment.rows.length,
                `${kind} ${key}: a repeated row`);
              assert.ok(alignment.values.length>0,`${kind} ${key} has no value cells.`);
              for(const cell of alignment.values) assert.equal(cell.align,'right',`${kind} ${key}: ${cell.text}`);
              for(const label of alignment.labels) assert.equal(label.align,'left',`${kind} ${key}: ${label.text}`);
              for(const group of new Set(alignment.values.map(cell=>cell.group))) {
                const rights=alignment.values.filter(cell=>cell.group===group).map(cell=>cell.right);
                assert.ok(Math.max(...rights)-Math.min(...rights)<=1,`${kind} ${key}: value edges differ.`);
              }
              assert.ok(alignment.left>=0 && alignment.right<=width,
                `${kind} ${key}: `+JSON.stringify(alignment));
              if (comparisonImages) comparisons.push({tooltipAlignment:true,kind,key,theme,width,...alignment});
            }
            await show(readings.macroute_reason);
            await evaluate(`showTip(proofTip('wait', 2),${width/2},420)`);
            const tip = await evaluate(`(() => {
              const node=document.querySelector('#tip'), rect=node.getBoundingClientRect();
              return {text:node.innerText,left:rect.left,right:rect.right};
            })()`);
            assert.ok(tip.text.includes('natedev') && tip.text.includes(localReason),tip.text);
            assert.equal(tip.text.split(localReason).length-1,1,tip.text);
            assert.ok(!tip.text.includes('Mac: no,'),tip.text);
            const memory=await evaluate(`Object.fromEntries(tooltipRows(proofTip('wait', 2),latest).map(row=>[row.label,row.value]))`);
            // The user, 11-30 (List 880): a waiting row's tooltip keeps Needs and shows no other memory terms.
            assert.ok(memory.Needs && !('Free' in memory) && !('Short by' in memory),`A waiting step shows only Needs: ${tip.text}`);
            assert.ok(tip.left>=0 && tip.right<=width,JSON.stringify(tip));
            if (comparisonImages) comparisons.push({localReason:true,theme,width,...tip});
          }
        }
        await saveScreenshot('direct-cargo-local-reason-dark-desktop');
        await capture('direct-cargo-local-reason-dark-tooltip','#tip');

        await call('Emulation.setEmulatedMedia', {features:[{name:'prefers-color-scheme',value:'dark'}]});
        await call('Emulation.setDeviceMetricsOverride',{width:1400,height:1100,deviceScaleFactor:1,mobile:false});
        await navigate('memory_live.html');
        const mockState = structuredClone(legendReading);
        const shotAt = mockState.read_at;
        const bytes = gib => gib * 1024**3;
        Object.assign(mockState,{cap:18.3,total:51.4,taken:18.3,used:10.2,reserved:8.1,room:0,shortfall:0});
        Object.assign(mockState.ram,{queued_builds_bytes:bytes(10.2),build_tools_bytes:0,ci_bytes:0,
          rust_analyzer_bytes:0,sccache_bytes:0,other_build_tools_bytes:0,
          safety_target_bytes:bytes(4),safety_covered_bytes:bytes(4),safety_missing_bytes:0,
          swap_target_bytes:bytes(2.1),swap_covered_bytes:bytes(2.1),swap_missing_bytes:0,
          build_covered_bytes:bytes(8.1),build_target_bytes:bytes(8.1),build_missing_bytes:0,
          available_bytes:bytes(14.2),total_bytes:bytes(51.4),cap_bytes:bytes(18.3),room_bytes:0,shortfall_bytes:0});
        mockState.build_reserve = {growth_bytes:bytes(10.125),share_percent:80,between_steps_bytes:0,unread_bytes:0};
        mockState.waiters = [
          {name:'fps test',unit:'fps',showrunner:'hana',since:shotAt-720,place:1,why:'memory',need:1,free:0,
            runs_on:'natedev or mac',first_in_line:true,head_room:{unavailable:'',rows:[{label:'Queue cap',gib:18.3},
              {label:'− Builds',gib:10.2},
              {label:'− Build reserved',gib:8.1},{label:'= Free',gib:0}]}},
          {name:'cables build',unit:'cables',showrunner:'hana',since:shotAt-51*3600,
            place:2,why:'its turn',need:1,free:0,runs_on:'natedev',because:localReason}];
        const waitingState = {...mockState,waiters:[{...mockState.waiters[1],place:1,why:'memory',
          first_in_line:true,because:'edits the merged checkout'}]};
        mockState.walk = [{name:'cables build',unit:'cables',showrunner:'hana',runner:'worker',worker:'codex2',
          started_at:shotAt-840,used:3.2,reserved:2,counted:5.2,queued:true,machine:'natedev',
          progress:{kind:'RowProgress',phase:'testing',done:412,total:993,percent:100*412/993,unit:'tests'}}];
        await show(mockState);
        // Compare every global legend reference in both covered and shortfall states.
        for(const state of [mockState,readings.head_memory,readings.head_shortfall,readings.head_swap_shortfall]) {
          await show(state);
          const {references,swapNote,capSums} = await evaluate(`(() => {
            const legend = Object.fromEntries([
              ...RAM_BLOCKS.map(([key,name])=>[name,document.getElementById('v-'+key).textContent]),
              ['Builds',document.querySelector('#v-g-builds').textContent],
              ['Free RAM',document.querySelector('#v-g-free').textContent],
              ['System reserved',document.querySelector('#v-system').textContent],
              ['Queue cap',document.querySelector('#v-cap').textContent],
              ['Everything else',document.querySelector('#v-g-else').textContent]]);
            const keys=Object.keys(TIPS).filter(key=>key!=='shortfall')
              .concat(latest.waiters.flatMap((row,index)=>row.head_room?[proofTip('wait',index)]:[]));
            const references = keys.flatMap(key=>tooltipRows(key,latest).flatMap(row=> {
              const label=row.label.replace(/^[+−=] /,'');
              return label in legend ? [{key,label,value:row.value,legend:legend[label]}] : [];
            }));
            const swapNote = document.querySelector('#swap-reserve').textContent;
            const capSums = Object.keys(TIPS).concat((latest.waiters||[]).map((row,index)=>proofTip('wait',index)))
              .map(key=>({key,rows:tooltipRows(key,latest)})).filter(tip=>tip.rows.some(row=>row.label==='Queue cap'));
            return {references,swapNote,capSums};
          })()`);
          for(const reference of references) assert.equal(reference.value,reference.legend,
            'A tooltip changes a legend amount: '+JSON.stringify(reference));
          const swapLegend = references.find(reference=>reference.key==='swap' && reference.label==='Swap coming back');
          assert.equal(swapNote,`Swap coming back: ${swapLegend.legend}`);
          for(const tip of capSums) assert.ok(!tip.rows.some(row=>/Safety net|Swap coming back/.test(row.label)),
            'A cap sum includes a system reserve: '+tip.key);
          if (comparisonImages) comparisons.push({legendReferences:references});
        }
        await call('Emulation.setEmulatedMedia', {features:[{name:'prefers-color-scheme',value:'dark'}]});
        const mockTips = [['queue-cap','cap'], ['waiting',null],
          ['first-in-line',proofTip('wait',0,mockState)], ['running',proofTip('row',0,mockState)],
          ['build-reserved','reserved'], ['long-reason',proofTip('wait',1,mockState)]];
        await show(mockState);
        for (const [name,mockKey] of gateMode ? mockTips.slice(0,1) : mockTips) {
          if (name==='waiting') await show(waitingState);
          const key = mockKey ?? proofTip('wait',0,waitingState);
          const shape = await evaluate(`(() => {
            showTip(${JSON.stringify(key)},700,700);
            const grid = document.querySelector('#tip > .tip');
            const style = getComputedStyle(grid);
            const labels = [...grid.querySelectorAll(':scope > dt')];
            const values = labels.map(label=>label.nextElementSibling);
            const long = grid.querySelector('.long');
            const box = grid.getBoundingClientRect();
            return {grids: grid.querySelectorAll('dl').length + 1, columns:style.gridTemplateColumns.split(' ').length,
              title:grid.querySelectorAll('dt.title').length, dark:matchMedia('(prefers-color-scheme: dark)').matches,
              labels:labels.map(cell=>[getComputedStyle(cell).textAlign,cell.getBoundingClientRect().left]),
              values:values.map(cell=>[getComputedStyle(cell).textAlign,cell.getBoundingClientRect().right]),
              fits:box.left>=0 && box.right<=innerWidth &&
                box.top>=0 && box.bottom<=innerHeight,
              long:long ? [getComputedStyle(long).textAlign,getComputedStyle(long).gridColumn] : null,
              rows:tooltipRows(${JSON.stringify(key)},latest)};
          })()`);
          const {rows, labels, values} = shape;
          // The box of a running row has a third column for its status. The other boxes have two columns.
          assert.deepEqual([shape.grids,shape.columns,shape.title,shape.dark,shape.fits],[1,name==='running' ? 3 : 2,1,true,true],name);
          assert.ok(labels.every(([align,left])=>align==='left' && left===labels[0][1]),name);
          assert.ok(values.every(([align,right])=>align==='right' && right===values[0][1]),name);
          assert.ok(rows.every(({label,value})=>!label.includes(':') && !/[.!?]$/.test(value)),name);
          assert.equal(new Set(rows.map(({label,value})=>label+'  '+value)).size,rows.length,name);
          assert.deepEqual(shape.long,name==='long-reason' ? ['left','1 / -1'] : null,name);
          await capture(name,'#tip',comparisonImages || tipDesignComparison);
          console.log(JSON.stringify({tooltip:name,rows:rows.map(({label,value})=>[label,value]),dark:shape.dark}));
          const amounts=Object.fromEntries(rows.map(row=>[row.label,row.value]));
          if(name==='waiting') assert.deepEqual([amounts['Place in line'],/^<?\d+\.\d GiB$/.test(amounts.Needs),amounts.Free,amounts['Short by']],
            ['1',true,undefined,undefined]);
          const tenths=memoryTenths;
          if(amounts.Free||amounts['= Free']) assert.equal(tenths(amounts['Short by']||'0'),
            Math.max(0,tenths(amounts.Needs)-tenths(amounts.Free||amounts['= Free'])));
          if(name==='first-in-line') assert.ok(['Queue cap','− Builds','− Build reserved','= Free','Short by']
            .every(label=>!(label in amounts)) && /^<?\d+\.\d GiB$/.test(amounts.Needs),name);
          // List 1086: the row memory bar shows the run's use and reserve; the running tooltip does not repeat them.
          if(name==='running') assert.ok(['Uses','+ Build reserved','= In queue cap'].every(label=>!(label in amounts)),name);
          if(name==='queue-cap') assert.equal(tenths(amounts['Queue cap']),
            tenths(amounts.Builds)+tenths(amounts['+ Build reserved'])+tenths(amounts['+ Free']));
          if(name==='build-reserved') assert.equal(tenths(amounts['= Target']),
            Math.round(tenths(amounts['Room to grow'])*parseFloat(amounts['× Share held'])/100));
          if (comparisonImages) comparisons.push({mock:name,rows});
          if (name==='waiting') await show(mockState);
        }

        // Both swap images use the same current reading and dark desktop viewport.
        mockState.swap.reserve_share_percent=20;
        for(const version of ['before','after']) {
          if(version==='before' && !swapBeforePage) continue;
          await navigate(version==='before'?'swap-before.html':'memory_live.html');
          await show(mockState);
          await evaluate("showTip('swap',700,700)");
          const rows=version==='after' ? await evaluate("tooltipRows('swap',latest)")
            : await evaluate("document.querySelector('#tip').innerText");
          if(version==='after') {
            const share=rows.findIndex(row=>row.label==='Share held');
            assert.equal(rows[share].value,'20.0%');
            assert.ok(!rows.some(row=>row.label==='Target'));
            assert.equal(rows.find(row=>row.kind==='title').value,'2.1 GiB');
            const alignment=await evaluate("getComputedStyle(document.querySelector('#tip dt').nextElementSibling).textAlign");
            assert.equal(alignment,'right');
          }
          await capture('swap-'+version,'#tip');
          if (comparisonImages) comparisons.push({swapShare:version,rows});
        }

        // A gate job's tooltip says what the job changes, below its title (#109).
        await call('Emulation.setEmulatedMedia', {features:[{name:'prefers-color-scheme',value:'dark'}]});
        await call('Emulation.setDeviceMetricsOverride',{width:1400,height:1100,deviceScaleFactor:1,mobile:false});
        const gateReading=structuredClone(base);
        const gateIndex=gateReading.walk.findIndex(row=>row.queued);
        assert.ok(gateIndex>=0,'The base reading has no queued run.');
        const gateAbout='Merges the checkpoint into the sdlc branch, runs every test module, then pushes sdlc';
        const gateRow=gateReading.walk[gateIndex];
        Object.assign(gateRow,{name:'natemerge integrate',unit:'natemerge',title:{unit:'natemerge',step:'integrate'},
          about:gateAbout,changes:'sdlc branch',showrunner:'sdlc',machine:'natedev',used:6.2,reserved:2.8,counted:9,
          started_at:gateReading.read_at-600});
        delete gateRow.caller;
        // The user, 11-16: "Uses 0.0 GiB? ... has to be a bug". The gate row shows a real use, not memory parts.
        delete gateRow.parts;
        await show(gateReading);
        await evaluate(`showTip(proofTip('row', ${gateIndex}),700,420)`);
        const gateTip=await evaluate("[...document.querySelectorAll('#tip dt, #tip dd')].map(cell=>cell.textContent)");
        assert.ok(gateTip[0].startsWith('natemerge · integrate'),'The gate tooltip title: '+gateTip[0]);
        assert.ok(!gateTip.includes('Work') && !gateTip.includes(gateAbout),'The gate tooltip still shows its work (List 557).');
        assert.equal(gateTip[gateTip.indexOf('Changes')+1],'sdlc branch');
        // List 1086: the row memory bar shows the use, so the tooltip has no Uses line.
        assert.ok(!gateTip.includes('Uses'),'The gate tooltip still shows Uses.');
        assert.equal(await evaluate(`document.querySelector('.wrow[data-tip="' + proofTip('row', ${gateIndex}) + '"] .used-amount')?.textContent`),'6.2 GiB');
        await capture('gate-tooltip-dark-desktop','#tip');
        const rowAskWidth = rowAskComparison ? 1440 : 1400;
        const dataColumns = () => evaluate(`[...document.querySelectorAll('.walk-table th[scope="col"]:not(.row-action, .kill)')].map(cell => {
          const box = cell.getBoundingClientRect();
          return {text:cell.textContent,left:box.left,width:box.width};
        })`);
        let beforeColumns;
        if (rowAskComparison) {
          assert.ok(beforePage, 'The row comparison needs the previous page.');
          await call('Emulation.setDeviceMetricsOverride', {width:rowAskWidth,height:1100,deviceScaleFactor:1,mobile:false});
          servedReading = gateReading;
          await navigate('before.html');
          assert.equal(await evaluate("document.querySelectorAll('.row-add').length"), 0);
          beforeColumns = await dataColumns();
          await capture('before-rows-dark','#walk');
          await navigate('memory_live.html');
        }
        const gateButton = `'tr[data-tip="' + proofTip('row', ${gateIndex}) + '"] .row-add'`;
        assert.deepEqual(await evaluate(`(() => {
          const button = document.querySelector(${gateButton});
          return {label:button.getAttribute('aria-label'),icon:!!button.querySelector('.lucide-plus'),
            queued:document.querySelectorAll('tr.wait .row-add').length};
        })()`), {label:'New item for natemerge integrate',icon:true,queued:gateReading.waiters.length});
        const actions = await evaluate(`[...document.querySelectorAll('.row-add')].map(button => {
          const cell = button.closest('td');
          const box = button.getBoundingClientRect();
          return {last:cell.nextElementSibling === cell.parentElement.lastElementChild,
            next:cell.nextElementSibling?.className, column:cell.className,
            left:box.left, right:box.right, width:box.width};
        })`);
        assert.ok(actions.length > 1);
        for (const action of actions) {
          assert.equal(action.last, true);
          assert.equal(action.next, 'kill');
          assert.equal(action.column, 'row-action');
          assert.equal(action.left, actions[0].left);
          assert.equal(action.width, 22);
          assert.ok(action.right <= rowAskWidth, 'The action column is outside the desktop view.');
        }
        if (rowAskComparison) {
          assert.deepEqual(await dataColumns(), beforeColumns, 'The action column moved a data column.');
          await capture('after-rows-dark','#walk');
        }
        const rowAskStep = async (step, expression) => {
          let timer;
          try {
            return await Promise.race([evaluate(expression), new Promise((_, reject) => {
              timer = setTimeout(() => reject(new Error(step + ' timed out.')), 5000);
            })]);
          } finally {
            clearTimeout(timer);
          }
        };
        const openRowAsk = (selector = gateButton) => rowAskStep('Load New item recipients', `(async () => {
          const dialog = document.querySelector('#review-new-item');
          const loaded = new Promise(resolve => {
            const options = dialog.querySelector('[data-recipients]');
            const observer = new MutationObserver(() => {
              if (options.querySelector('input')) { observer.disconnect(); resolve(); }
            });
            observer.observe(options, {childList:true});
          });
          const button = document.querySelector(${selector});
          button.click();
          await loaded;
          const preview = dialog.querySelector('.new-item-evidence .tip');
          const tooltip = document.createElement('template');
          tooltip.innerHTML = tooltipHtml(button.closest('tr').dataset.tip, latest);
          const bounds = dialog.getBoundingClientRect();
          const reason = dialog.querySelector('[data-owner-reason]');
          return {open:dialog.matches(':modal'),
            recipient:dialog.querySelector('[name="recipient_id"]:checked')?.value,
            reason:reason.hidden ? '' : reason.firstElementChild.textContent,
            kind:dialog.querySelector('[name="kind"]:checked').value, sameTip:preview.isEqualNode(tooltip.content.firstElementChild),
            fits:bounds.left >= 0 && bounds.right <= innerWidth && bounds.top >= 0 && bounds.bottom <= innerHeight,
            evidence:dialog.querySelector('.new-item-evidence').textContent};
        })()`);
        const checkRowAsk = dialog => {
          assert.deepEqual({...dialog,evidence:undefined},
            {open:true,recipient:'fixture-avery',reason:rowRecipientReason,kind:'question',
              sameTip:true,fits:true,evidence:undefined});
          assert.ok(!dialog.evidence.includes(gateAbout) && dialog.evidence.includes('Overall memory'));
        };
        const submitRowAsk = async row => {
          submittedItem = undefined;
          const result = await rowAskStep('Send New item evidence', `(async () => {
            const dialog = document.querySelector('#review-new-item');
            const created = new Promise(resolve => document.addEventListener('review-item-created', resolve, {once:true}));
            const words = dialog.querySelector('textarea');
            words.value = 'Can we check this gate?';
            words.dispatchEvent(new Event('input', {bubbles:true}));
            dialog.querySelector('[type="submit"]').click();
            const closedAtSend = !dialog.open;
            const {detail} = await created;
            return {closedAtSend,id:detail.id};
          })()`);
          assert.deepEqual(result, {closedAtSend:true,id:'Q1'});
          assert.equal(submittedItem.recipient_id, 'fixture-avery');
          assert.equal(submittedItem.page, undefined);
          assert.equal(submittedItem.words, 'Can we check this gate?');
          const evidence = submittedItem.evidence;
          assert.equal(evidence.kind, 'build-step');
          assert.equal(evidence.step_id, row.key);
          assert.equal(evidence.title, row.name);
          assert.equal(evidence.owner, row.showrunner);
          assert.ok(evidence.cells.some(cell => cell.label === 'Machine' && cell.value === 'natedev'));
          assert.ok(evidence.cells.every(cell => cell.label), 'Evidence includes the action column.');
          assert.ok(evidence.memory.segments.some(segment => segment.label === 'Queued builds' && segment.gib > 0));
          assert.ok(evidence.tip.some(entry => entry.label === 'Changes' && entry.value === 'sdlc branch'));
          assert.ok(!evidence.tip.some(entry => entry.text === gateAbout));
        };
        checkRowAsk(await openRowAsk());
        if (rowAskComparison) await capture('after-dialog-dark','#review-new-item');
        await submitRowAsk(gateRow);

        const waiting = await openRowAsk("'tr.wait .row-add'");
        assert.deepEqual([waiting.recipient, waiting.reason], ['fixture-avery', rowRecipientReason]);
        await evaluate("document.querySelector('dialog:modal [data-cancel]').click()");

        const evidenceReading = structuredClone(gateReading);
        const evidenceRow = evidenceReading.walk[gateIndex];
        Object.assign(evidenceRow, {key:'gate-without-unit', name:'Builds gate', unit:'',
          title:{unit:'', step:'Builds gate'}, showrunner:'builds'});
        delete evidenceRow.started_by;
        await show(evidenceReading);
        checkRowAsk(await openRowAsk());
        await submitRowAsk(evidenceRow);
        if (!gateMode) {
          await call('Emulation.setDeviceMetricsOverride', {width:390,height:844,deviceScaleFactor:1,mobile:false});
          const mobileActions = await evaluate(`(async () => {
            await new Promise(resolve => requestAnimationFrame(() => requestAnimationFrame(resolve)));
            const scroll = document.querySelector('.walk-scroll');
            const buttons = [...scroll.querySelectorAll('.row-add')];
            return {width:innerWidth,
              buttons:buttons.map(button => {
                button.scrollIntoView({block:'center',inline:'nearest'});
                scroll.scrollLeft = scroll.scrollWidth;
                const bounds = button.getBoundingClientRect(), clip = scroll.getBoundingClientRect();
                const hit = document.elementFromPoint(bounds.left + bounds.width / 2, bounds.top + bounds.height / 2);
                const visible = bounds.width === 22 && bounds.height === 22 && bounds.left >= clip.left &&
                  bounds.right <= clip.right && bounds.left >= 0 && bounds.right <= innerWidth && button.contains(hit);
                return {visible,bounds:bounds.toJSON(),clip:clip.toJSON(),hit:hit?.tagName};
              })};
          })()`);
          assert.equal(mobileActions.width, 390);
          assert.ok(mobileActions.buttons.length === actions.length &&
            mobileActions.buttons.every(button => button.visible),
            'A plus button is clipped at 390 px. ' + JSON.stringify(mobileActions));
          await evaluate(`document.querySelector(${gateButton}).scrollIntoView({block:'center',inline:'nearest'})`);
          checkRowAsk(await openRowAsk());
          await evaluate("document.querySelector('#review-new-item [data-cancel]').click()");
          await call('Emulation.setDeviceMetricsOverride',
            {width:rowAskWidth,height:1100,deviceScaleFactor:1,mobile:false});
        }
        if (awsCostsComparison) {
          servedReading = readings.aws_costs;
          await navigate('memory_live.html');
          await show(readings.aws_costs);
          await captureAwsCosts(evaluate, call);
        }
        if (comparisonImages) {
          await show(base);
          await evaluate('hideTip()');
          const endClip=await evaluate(`(() => {
            document.querySelector('[data-page-action="builds-swap"]').click();
            const box=document.querySelector('#builds-swap-dialog').getBoundingClientRect();
            return {x:box.left,y:box.top+scrollY,width:box.width,height:box.height,scale:1};
          })()`);
          await saveScreenshot('after-dark-desktop',{captureBeyondViewport:true,clip:endClip});
          await evaluate("document.querySelector('#builds-swap-dialog [data-close]').click()");
        }

        await show(base);
        const [[captureRequest]] = await Promise.all([
          once(server, 'page-capture', {signal:AbortSignal.timeout(5000)}),
          evaluate(`(() => {
            document.querySelector('#pill').click();
            document.querySelector('#builds-swap-dialog [data-owner-new]').click();
            return document.querySelector('#review-new-item').matches(':modal');
          })()`).then(open => assert.ok(open, 'New item does not open above Swap.')),
        ]);
        assert.equal(captureRequest.place, '/memory_live.html');
        const snapshot = gunzipSync(Buffer.from(captureRequest.document_gzip, 'base64')).toString('utf8');
        const captureDialogs = await evaluate(`(() => {
          const copy = new DOMParser().parseFromString(${JSON.stringify(snapshot)}, 'text/html');
          return [...copy.querySelectorAll('dialog[open][data-capture-modal]')].map(dialog => dialog.id);
        })()`);
        assert.deepEqual(captureDialogs, ['builds-swap-dialog'], 'The snapshot keeps Swap open and omits New item.');

        if (comparisonImages) {
          await writeFile(join(folder,'proof.json'),JSON.stringify({proofs,comparisons,
            failures:failures.map(({cards,...state})=>state)},null,2)+'\n');
        }
        console.log(JSON.stringify({pass:true,views:themes.length*widths.length,...(callerFolder ? {output:folder} : {})}));
      }
    } finally {
      browser?.stdin.end(debuggerError?.message);
      await browserEnded;
    }
  } finally {
    // A shared Chrome keeps its connections to this server open after its tab closes, and they keep node running.
    server.close();
    server.closeAllConnections();
  }
} finally {
  if (!callerFolder || runningCardShots || runningHeaderShot) await rm(folder,{recursive:true,force:true});
}
