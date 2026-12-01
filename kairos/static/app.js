(() => {
  'use strict';
  const $ = id => document.getElementById(id);
  const form = $('settings');
  const sidebar = new SettingsSidebar();
  const strategyReview = new StrategyReview($('review-settings'));
  const priceChart = new LiveChart('#chart', 'var(--success)', 'price', Number($('candle-interval').value));
  const equityChart = new LiveChart('#equity-chart', 'var(--accent)', 'equity');
  ChartIndicators.bind(priceChart);
  priceChart.bindNavigation($('chart-navigation'));
  priceChart.bindReadout($('chart-ohlc'));
  priceChart.bindFibonacciStatus($('fibonacci-status'));
  const number = value => value == null ? '—' : Number(value).toLocaleString(undefined, {maximumFractionDigits: 8});
  const money = value => value == null ? '—' : Number(value).toLocaleString(undefined, {minimumFractionDigits: 2, maximumFractionDigits: 2});
  const time = ts => new Date(ts * 1000).toLocaleTimeString();
  let state, csrf, chartPair, pairs = [], initialized = false, busy = false, events = [], lastMarket, lastPortfolio;
  let tickers = {}, connected = false, separateWorker = false, assetNames = {};
  let candleGeneration = 0, candleReceived = 0, candleError = '', candleSource = '';
  let settingsSchema, settingsForm, settingsHelp;
  let historyRevision, historyGeneration = 0, historyFloor = 0;
  const scheduledStrategy = strategy => settingsSchema.strategies[strategy].scheduled;
  const assessmentView = new AssessmentView($('assessment-viz'));
  const marketPicker = new MarketPicker(request, pair => saveChartMarket(pair), markets => {
    strategyMarketPicker.setPairs(markets);
    if (state) { updateStrategyMarket(); restoreChartMarket(); }
  });
  const strategyMarketPicker = new StrategyMarketPicker();
  const accountView = new AccountView(request);
  const okx = new OKXOperations(request, render, message);
  let lastNativeQuote;
  Promise.all([document.fonts.load('400 12px "Kairos Icons"'), document.fonts.load('900 12px "Kairos Icons"')])
    .then(faces => { if (faces.every(loaded => loaded.length)) document.documentElement.classList.add('icons-ready'); })
    .catch(() => { /* Licensed Pro files are optional; keep the text icon fallbacks. */ });

  const records = new RecordsPanel($('records-panel'), selectTab);
  function selectTab(tab) {
    if (tab.closest('#settings-sidebar')) {
      sidebar.reveal(tab.id);
      form.hidden = tab.id === 'review-tab';
      $('settings-section-title').textContent = tab.title;
    }
    for (const sibling of tab.closest('[role="tablist"]').querySelectorAll('[role="tab"]')) {
      const selected = sibling === tab;
      sibling.setAttribute('aria-selected', String(selected));
      sibling.tabIndex = selected ? 0 : -1;
      $(sibling.getAttribute('aria-controls')).hidden = !selected;
    }
    if (tab.closest('#records-panel')) records.setOpen(true);
    const panel = $(tab.getAttribute('aria-controls'));
    const scroll = panel.closest('.settings-scroll');
    if (scroll) scroll.scrollTop = 0;
    if (tab.id === 'accounts-tab') accountView.open();
  }
  for (const list of document.querySelectorAll('[role="tablist"]')) {
    const tabs = [...list.querySelectorAll('[role="tab"]')];
    for (const tab of tabs) {
      tab.addEventListener('click', () => {
        if (tab.closest('#settings-sidebar') && sidebar.expanded && sidebar.selected === tab.id) {
          sidebar.setOpen(false);
        } else if (tab.closest('#records-panel')) records.click(tab);
        else selectTab(tab);
      });
      tab.addEventListener('keydown', event => {
        const i = tabs.indexOf(tab);
        const vertical = list.getAttribute('aria-orientation') === 'vertical';
        const keys = {[vertical ? 'ArrowDown' : 'ArrowRight']: (i+1)%tabs.length, [vertical ? 'ArrowUp' : 'ArrowLeft']: (i+tabs.length-1)%tabs.length, Home: 0, End: tabs.length-1};
        const next = keys[event.key];
        if (next === undefined) return;
        event.preventDefault();
        selectTab(tabs[next]); tabs[next].focus();
      });
    }
  }
  for (const button of document.querySelectorAll('.workspace-switcher button')) {
    button.addEventListener('click', () => {
      document.querySelector('.workspace').dataset.view = button.dataset.view;
      for (const sibling of document.querySelectorAll('.workspace-switcher button')) sibling.setAttribute('aria-pressed', String(sibling === button));
    });
  }
  // Reveal the first invalid field before native validation tries to focus it.
  form.addEventListener('invalid', event => {
    if (event.target !== form.querySelector('input:invalid, select:invalid')) return;
    const panel = event.target.closest('[role="tabpanel"]');
    if (panel) selectTab($(panel.getAttribute('aria-labelledby')));
  }, true);

  let messageTimer;
  function message(text) {
    clearTimeout(messageTimer);
    $('message').textContent = text;
    messageTimer = setTimeout(() => { $('message').textContent = ''; }, 15000);
  }
  async function request(path, body, signal) {
    const options = body === undefined ? {} : {method: 'POST', headers: {'Content-Type': 'application/json', 'X-CSRF-Token': csrf}, body: JSON.stringify(body)};
    const response = await fetch(`/api/${path}`, {...options, credentials: 'same-origin', signal});
    if (response.status === 401) { location.replace('/login'); throw new Error('Sign in required'); }
    const data = await response.json();
    if (!response.ok) throw new Error(data.error || `HTTP ${response.status}`);
    return data;
  }
  function symbol() { return chartPair?.symbol; }
  function decisionLabel(decision) {
    const inventory = decision.state?.inventory;
    return decision.action === 'hold' && inventory != null && Number(inventory) === 0 ? 'wait' : decision.action;
  }
  function decisionContext(decision) {
    if (decision.deterministic) return decision.reason || '';
    if (decision.action !== 'hold') return '';
    const input = decision.state || {};
    const parts = ['No order requested; allocation unchanged.'];
    if (decisionLabel(decision) === 'wait') {
      parts.push(input.product === 'spot' ? `No ${input.symbol?.split('/')[0] || 'base-asset'} inventory to hold or sell.` : 'No open position in this market.');
    }
    if (input.strategy === 'htf' && input.entry_eligible === false) {
      const move = (Number(input.eight_candle_return_bps)/100).toFixed(3);
      const threshold = input.round_trip_cost_bps == null ? '' : `; required >${(Number(input.round_trip_cost_bps)/100).toFixed(3)}% plus a rising trend`;
      parts.push(`HTF buy filter not met: eight-candle move ${move}%${threshold}.`);
    }
    return parts.join(' ');
  }
  const candlePoller = new VisiblePoller(async signal => {
    if (!chartPair?.id) return;
    const generation = candleGeneration;
    const pair = chartPair.id, interval = Number($('candle-interval').value);
    try {
      const data = await request(`candles?${new URLSearchParams({pair, interval})}`, undefined, signal);
      if (signal.aborted || generation !== candleGeneration) return;
      if (data.pair !== pair || data.interval !== interval) throw new Error('Candle market or interval mismatch');
      priceChart.volumeUnit = data.volume_unit || 'base asset';
      priceChart.setCandles(data.candles);
      candleReceived = data.received; candleError = ''; candleSource = data.source || '';
    } catch (error) {
      if (signal.aborted || generation !== candleGeneration || error.name === 'AbortError') return;
      candleError = `Candle feed unavailable: ${error.message} — retrying`;
    }
  }, 5000);
  function restartCandles() {
    candleGeneration++;
    candleReceived = 0; candleError = ''; candleSource = '';
    candlePoller.stop();
    if (!chartPair?.id) {
      candleError = 'Choose a chart market; this does not select an execution market or authorize trading.';
      $('candle-status').textContent = candleError;
      return;
    }
    $('candle-status').textContent = 'Loading candles…';
    candlePoller.start();
  }
  function updateStrategyMarket() {
    strategyMarketPicker.update({
      quote: state.settings.quote,
      quoteLabel: pairs.find(pair => pair.id === state.settings.pair)?.symbol.split('/')[1] || state.settings.quote,
      product: form.elements.namedItem('product').value,
      strategy: form.elements.namedItem('strategy').value,
      leverage: Number(form.elements.namedItem('leverage').value), mode: state.mode,
    });
  }
  for (const event of ['input', 'change']) form.addEventListener(event, () => {
    if (state) { updateProgramFields(); updateStrategyMarket(); }
  });
  function updateProgramFields() {
    const strategy = form.elements.namedItem('strategy').value;
    const derivative = form.elements.namedItem('product').value === 'futures';
    settingsForm.update();
    $('futures-settings').hidden = !derivative;
    $('twap-quantity-label').textContent = derivative ? 'Total contract quantity' : 'Total base quantity';
    $('close-futures').disabled = busy || state?.running || state?.settings.product !== 'futures';
    $('program-settings').hidden = !scheduledStrategy(strategy);
    $('bot-market-label').textContent = strategy === 'rebalance' ? 'Anchor market · basket configured below' : 'Bot market';
    $('new-program').disabled = busy || state?.running || strategy !== state?.settings.strategy || settingsSchema.strategies[strategy]?.retired;
    settingsHelp?.refresh();
  }
  function loadForm() {
    settingsForm.load(state.settings);
    updateStrategyMarket(); strategyMarketPicker.sync(); updateProgramFields();
  }
  function textRow(container, left, right) {
    const row = document.createElement('div'); row.className = 'holding';
    const name = document.createElement('span'), value = document.createElement('span');
    name.textContent = left; value.textContent = right; row.append(name, value); container.append(row);
  }
  function updateFeeStatus() {
    const fees = state?.fees, rows = fees?.markets || [];
    const stale = !rows.length || rows.some(row => row.stale || !row.received || Date.now()/1000 < row.received || Date.now()/1000-row.received >= fees.max_age_seconds);
    const received = rows.filter(row => row.received).map(row => row.received);
    const observed = received.length ? `Oldest snapshot ${time(Math.min(...received))} · ` : '';
    const text = fees?.estimated ? `${stale ? 'Planning fees unavailable; new orders blocked. ' : ''}${fees.note}` : observed + (stale ? 'Fees unavailable or stale; new orders blocked. Check selected markets and Kraken fee-query access.' : `valid for ${fees.max_age_seconds}s. Spread, slippage, funding and borrowing are separate.`);
    if ($('fees-status').textContent !== text) $('fees-status').textContent = text;
    $('fees-status').classList.toggle('warning', stale);
  }
  function updateChartHeading() {
    const market = chartPair || {symbol: state.settings.pair};
    $('chart-symbol').textContent = MarketPicker.chartLabel(market, assetNames);
    $('chart-symbol').title = `${market.symbol}${$('chart-symbol').textContent !== market.symbol ? ' · Base asset name from CoinGecko' : ''}`;
    const interval = $('candle-interval').selectedOptions[0].textContent.replace(/m$/, '');
    const venue = {kraken: 'Kraken', alpaca: 'Alpaca', okx: 'OKX', 'okx-demo': 'OKX'}[state.exchange] || state.exchange;
    $('chart-meta').textContent = `· ${interval} · ${venue}`;
  }
  function showConnection(status) {
    const label = `Dashboard connection: ${status}`;
    $('connection-label').textContent = label;
    $('connection').title = label;
    $('connection').classList.toggle('connected', status === 'connected');
  }
  function render(next) {
    if ((state && next.exchange !== state.exchange) || settingsSchema.exchange !== next.exchange || pairs.some(pair => pair.exchange !== next.exchange)) { priceChart.setFibonacci(null, null); location.reload(); return; }
    if (historyRevision !== undefined && next.order_history_revision < historyRevision) return;
    const historyChanged = historyRevision !== undefined && next.order_history_revision !== historyRevision;
    historyRevision = next.order_history_revision;
    state = next;
    if (historyChanged) {
      historyFloor = Math.max(historyFloor, ...events.map(event => event.id));
      events = []; $('activity').replaceChildren(); priceChart.fills = []; priceChart.draw();
      refreshHistory().catch(error => message(`History refresh failed: ${error.message}. Reload to refresh records.`));
    }
    if (next.csrf) csrf = next.csrf;
    if (next.separate_worker) separateWorker = true;
    if (next.version && (!separateWorker || next.separate_worker)) {
      $('brand-version').textContent = `v${next.version}`;
      $('brand-version').hidden = false;
    }
    if (next.tickers) tickers = next.tickers;
    if (!initialized) { loadForm(); initialized = true; }
    const botPair = pairs.find(pair => pair.id === state.settings.pair) || {id: state.settings.pair, symbol: state.settings.pair};
    if (!chartPair?.id) chartPair = botPair;
    priceChart.empty.text(chartPair.id ? 'Waiting for candle history' : 'Choose a chart market');
    const selected = symbol();
    marketPicker.setSelected(chartPair);
    $('bot-market').textContent = botPair.symbol;
    $('bot-market-kind').textContent = state.settings.strategy === 'rebalance' ? 'ANCHOR MARKET' : 'BOT MARKET';
    $('bot-market').title = state.settings.strategy === 'rebalance' ? 'Show anchor chart; the configured basket controls which markets trade' : 'Show the bot’s configured market on the chart';
    $('chart-context').textContent = state.settings.strategy === 'rebalance' ? 'Basket strategy · chart only' : chartPair.id === botPair.id ? 'Bot market' : `${MarketPicker.kindLabel(chartPair)} · chart only · bot: ${botPair.symbol}`;
    $('chart-context').title = chartPair.execution_reason || MarketPicker.kindLabel(chartPair);
    $('chart-context').classList.toggle('browsing', chartPair.id !== botPair.id);
    if (lastMarket !== chartPair.id) {
      $('chart-market-icons').replaceChildren(MarketPicker.pairIcon(MarketPicker.iconSymbol(chartPair).split('/')[0]));
      priceChart.clear(); lastMarket = chartPair.id;
      $('price').textContent = '—'; $('bid-ask').textContent = 'Waiting for prices'; $('feed-age').textContent = '—';
      restartCandles();
    }
    const portfolio = `${state.mode}:${state.settings.product}`;
    if (lastPortfolio !== portfolio) {
      equityChart.clear(); priceChart.fills = []; priceChart.draw(); lastPortfolio = portfolio;
    }
    $('market-title').textContent = selected || state.settings.pair;
    updateChartHeading();
    priceChart.setFibonacci(state, chartPair);
    $('market-open').title = `${selected} · ${MarketPicker.kindLabel(chartPair)} · Chart only`;
    $('mode').value = state.mode;
    const hosted = state.exchange === 'alpaca', native = OKXOperations.enabled(state);
    const quote = native ? state.settings.quote : 'USD';
    okx.render(state, connected);
    if (native && lastNativeQuote !== quote) {
      lastNativeQuote = quote;
      for (const [id, label] of [['equity-label', 'Equity'], ['pnl-label', 'Day P&L'], ['exposure-label', 'Exposure']]) $(id).textContent = `${label} · ${quote}`;
      $('equity-note').textContent = `Session equity · ${quote} · Native accounted fees; unallocated assets excluded`;
      for (const [name, label] of Object.entries({paper_balance:'Hosted demo initial allocation',live_budget:'Real-money initial allocation',order_size:'Order cap',max_exposure:'Exposure cap',daily_loss:'Daily loss limit',twap_limit:'Parent limit'})) {
        const entry = settingsHelp?.entries.get(name); if (entry) entry.label.textContent = `${label} · ${quote}`;
      }
      settingsHelp?.refresh();
    }
    $('mode-badge').textContent = native ? (state.environment === 'demo' ? 'OKX DEMO · VIRTUAL FUNDS' : 'OKX LIVE · REAL FUNDS') : hosted ? 'ALPACA · PAPER' : state.mode === 'trading' ? 'KRAKEN · LIVE' : `KRAKEN · DRY-RUN · ${state.settings.product.toUpperCase()}`;
    $('exchange').value = state.exchange || 'kraken';
    $('exchange').disabled = busy || state.running || state.recovery_required;
    const stopAvailable = state.running || ((hosted || native) && state.orders?.some(order => !['closed','canceled','expired','rejected'].includes(order.status))) || state.paper_qualification_recovery?.status === 'claimed';
    $('quick-stop').hidden = !stopAvailable;
    $('quick-stop').disabled = busy || (!connected && !separateWorker);
    $('reset').hidden = hosted || native;
    $('mode-badge').classList.toggle('live', state.mode === 'trading');
    $('equity').textContent = money(state.equity);
    $('pnl').textContent = `${Number(state.daily_pnl) > 0 ? '+' : ''}${money(state.daily_pnl)}`;
    $('pnl').className = Number(state.daily_pnl) < 0 ? 'sell' : 'buy';
    $('exposure').textContent = money(state.exposure);
    $('exposure-cap').textContent = `Effective limit ${money(state.effective_exposure_cap)} ${quote}`;
    $('valuation-time').textContent = state.valuation_ts ? `Valued ${time(state.valuation_ts)}${Number(state.pending_fee_allowance_usd) > 0 ? ' · provisional fee allowance included' : ''}` : 'Not yet valued';
    if (state.valuation_ts && state.equity != null) equityChart.add(state.valuation_ts, Number(state.equity));
    $('engine-status').textContent = state.operations ? ({running:'Running',qualifying:'Paper check','settling-fees':'Running · fees pending',paused:state.start_block_reason ? 'Paused · qualification' : 'Paused',halted:'Halted · error','waiting-data':'Waiting · data','waiting-account':'Waiting · account','retry-wait':`Retry wait · ${state.scheduled_recovery?.attempts ?? 0}/5`}[state.operations.status] || state.operations.status) : state.running ? (state.fee_recovery ? 'Recovering fees' : state.data_recovery?.attempts ? 'Recovering data' : 'Running') : state.error ? 'Stopped · error' : 'Paused';
    $('engine-status').classList.toggle('running', state.operations ? state.operations.status === 'running' : state.running);
    $('engine-status').classList.toggle('waiting', ['qualifying','waiting-data','waiting-account','settling-fees','retry-wait'].includes(state.operations?.status));
    $('engine-status').classList.toggle('halted', state.operations?.status === 'halted');
    const definition = settingsSchema.strategies[state.settings.strategy];
    const retired = definition.retired;
    const retiredNotice = retired && !state.running ? 'Saved strategy retired. Choose and save a supported strategy for a new run. History and holdings are retained.' : '';
    if (retiredNotice && !state.error) $('engine-status').textContent = 'Paused · retired strategy';
    $('engine-strategy').textContent = definition.label + (retired ? ' · retired' : '');
    const engineNotice = [(!retired && state.start_block_reason) || state.error, retiredNotice].filter(Boolean).join(' ');
    $('engine-error').hidden = !engineNotice;
    $('engine-error').textContent = engineNotice;
    $('start').textContent = native ? (state.settings.strategy === 'twap' ? 'Preview TWAP…' : 'Preview Fibonacci…') : 'Start';
    $('start').hidden = state.running || retired || !!(state.error || state.start_block_reason);
    $('restart').hidden = state.running || (retired && !native) || !(state.error || state.start_block_reason);
    $('restart').textContent = state.start_block_reason ? 'Qualification required' : 'Restart engine';
    $('restart').title = state.start_block_reason || '';
    $('stop').hidden = !stopAvailable;
    $('reconcile').hidden = hosted && !state.manual_exit_reconciliation_available;
    $('reconcile').textContent = hosted ? 'Reconcile manual sale' : 'Reconcile';
    $('reconcile').disabled = hosted && (busy || !connected || state.running || !state.ready);
    $('start').disabled = busy || !connected || state.running || retired || !state.ready || state.recovery_required || !!state.start_block_reason;
    $('restart').disabled = busy || !connected || state.running || (retired && !native) || !state.ready || state.recovery_required || !!state.start_block_reason;
    $('settings-fields').disabled = busy || state.running;
    updateStrategyMarket(); updateProgramFields();
    $('mode').disabled = busy || !connected || hosted || native;
    $('trading-fees').replaceChildren();
    for (const row of state.fees?.markets || []) {
      const percent = value => value == null ? '—' : `${number(Number(value)/100)}%`;
      textRow($('trading-fees'), row.symbol, hosted ? `${percent(row.maker_bps)} passive / ${percent(row.taker_bps)} taker estimates` : `${percent(row.maker_bps)} maker · ${percent(row.taker_bps)} taker`);
    }
    updateFeeStatus();
    strategyReview.render(state, connected);
    const data = state.market_data;
    $('market-data-status').textContent = native ? `OKX U.S. ${state.environment} execution: ${data?.status || 'unavailable'} · ${data?.books_ready || 0}/${data?.books_total || 0} native books5 snapshots fresh. No live/demo or venue fallback. ${data?.error || ''} Chart candles are separate from strategy history. Fibonacci is available only on Demo.` : hosted ? `Alpaca execution data: ${data?.status || 'unavailable'} · ${data?.books_ready || 0}/${data?.books_total || 0} books fresh. Crypto: US WebSocket with bounded REST fallback. Equities: IEX only (not consolidated NBBO), regular sessions and whole shares. ${state.market_session && !state.market_session.is_open ? 'Session closed; no equity orders. Elapsed schedule slots are skipped, not queued.' : ''} Passive crypto limits have no post-only guarantee; GTC cancellation requires Kairos online.` : state.settings.product === 'futures' ? 'Execution data: Futures REST (separate adapter).' : data?.books_total ? `Execution data · last engine check: public WS ${data.status}, ${data.books_ready}/${data.books_total} books fresh.${data.candle_minutes ? ` ${data.candle_minutes}m candles; last read ${data.last_candle_source || 'pending'}.` : ''} ${data.error || 'REST bootstrap/recovery enabled.'}` : 'Execution data: REST; public streams not active.';
    $('market-data-status').classList.toggle('warning', state.settings.product !== 'futures' && !!data?.books_total && (data.books_ready < data.books_total || !!data.error));
    const decision = AssessmentView.matches(state.decision, state) ? state.decision : null;
    $('assessment-panel').dataset.strategy = state.settings.strategy;
    const scheduled = scheduledStrategy(state.settings.strategy);
    const rules = scheduled || definition.deterministic || (state.settings.strategy === 'htf' && state.settings.htf_policy === 'multibar-v2');
    const liveOption = $('mode').querySelector('option[value="trading"]');
    if (liveOption) liveOption.disabled = !!definition.paper_only;
    $('assessment-label').textContent = rules ? 'Strategy signals' : 'Jev assessment';
    $('assessment-kind').textContent = rules ? 'RULES' : 'MODEL';
    $('assessment-disclaimer').textContent = scheduled ? 'Scheduled orders and rebalancing do not guarantee profit. Missed or unfilled slices are not caught up automatically.' : rules ? 'Rule-based signals are not evidence of profitability. Price bounds, liquidity and data failures can prevent exits; Stop pauses protection checks.' : 'Model weights and directional bias are not calibrated probabilities of profit. Historical moves are not forecasts.';
    if (native && state.execution_cycle?.kind === 'execution_cycle') {
      const operation = state.execution_cycle;
      $('assessment-label').textContent = 'Execution diagnostic';
      $('assessment-kind').textContent = 'FINITE';
      $('assessment-disclaimer').textContent = 'Operational execution check only. An accepted or unfilled order is not a passed cycle. Dust remains owned and visible; no profitability claim.';
      $('decision').textContent = state.running ? 'Running' : 'Stopped';
      $('decision').className = '';
      $('confidence').textContent = `${operation.status.replaceAll('_', ' ')} · ${operation.phase}`;
      $('decision-context').textContent = operation.message || 'Confirmed ownership triggers the exit. Inspect finite-run evidence for actual execution.';
      $('decision-market').textContent = `${operation.instrument} · settled in ${operation.spending_currency}`;
      $('model-info').textContent = 'Finite authorization only · no model calls or automatic rearming';
      $('decision-inputs').textContent = JSON.stringify(operation, null, 2);
    } else if (scheduled) {
      const program = state.program;
      $('decision').textContent = AssessmentView.programStatus(program, state.running);
      $('decision').className = '';
      $('confidence').textContent = 'Deterministic rules · no model calls';
      $('decision-context').textContent = program?.status === 'complete' && program.execution ? `Schedule ended: ${program.execution.orders.filled} orders with fills, ${program.execution.orders.partial} partial, ${program.execution.orders.working} unresolved. ${program.execution.guard_skipped_slots} skipped checks; ${program.execution.missed_windows} missed windows. Unsold holdings remain owned; no automatic retry.` : program?.message || 'No run started. Save settings, then Start with a pre-funded allocation.';
      $('decision-market').textContent = state.settings.strategy === 'rebalance' ? `Basket: ${state.settings.rebalance_targets}` : `Program market: ${botPair.symbol}`;
      $('model-info').textContent = program ? `${program.orders} orders · ${number(program.spent_including_fees)} ${quote} turnover ${hosted ? 'incl. planning fee reserves' : 'incl. fees'} · ${program.skipped_slots} missed slots${program.next_at ? ` · Next ${new Date(program.next_at*1000).toLocaleString()}` : ''}` : 'Schedules persist across restarts. A completed run never rearms automatically.';
      $('decision-inputs').textContent = JSON.stringify(program || {}, null, 2);
    } else if (decision) {
      $('decision').textContent = decisionLabel(decision);
      $('decision').className = decision.action === 'buy' ? 'buy' : decision.action === 'sell' ? 'sell' : '';
      const confidence = AssessmentView.number(decision.confidence);
      $('confidence').textContent = decision.deterministic ? `DETERMINISTIC · ${decision.mode.toUpperCase()} · ${decision.state?.candle_minutes || '—'} MINUTE` : confidence != null && confidence >= 0 && confidence <= 1 ? `${(confidence*100).toFixed(1)}% confidence in ${decision.model_action || (decision.action === 'hold' ? 'no trade' : decision.action)}` : 'Confidence unavailable';
      $('decision-context').textContent = decisionContext(decision);
      $('decision-market').textContent = `Assessment market: ${decision.state?.symbol || decision.pair}`;
      $('model-info').textContent = decision.deterministic ? `${time(decision.ts)} · ${decision.mode}` : `${decision.model} · ${decision.latency_ms} ms · ${time(decision.ts)} · ${decision.mode}`;
      $('decision-inputs').textContent = JSON.stringify(decision.state, null, 2);
    } else {
      $('decision').textContent = state.scalp?.position ? 'Saved plan' : 'Waiting'; $('decision').className = '';
      $('confidence').textContent = '—'; $('decision-context').textContent = '';
      $('decision-market').textContent = '';
      $('model-info').textContent = $('decision-inputs').textContent = state.decision ? 'Previous assessment belongs to another configuration.' : 'No assessment yet.';
    }
    $('htf-review-status').hidden = !state.htf_review;
    $('htf-review-status').textContent = state.htf_review ? `${state.htf_review.status} · Jev cadence ≥${state.htf_review.interval_seconds}s${state.htf_review.window_end ? ` · window ends ${new Date(state.htf_review.window_end * 1000).toLocaleTimeString()}` : ''}` : '';
    const summary = state.decision_summary;
    const run = state.execution_run;
    $('signal-counts').textContent = run && summary ? `Run ${run.id.slice(0, 8)} · revision ${run.execution_revision} · ${summary.assessments} assessments: ${summary.actions.buy} buy / ${summary.actions.sell} sell / ${summary.actions.hold} hold. ${run.filled_orders} filled orders · trading fees ${Object.entries(run.paid_fees).map(([currency, value]) => `${money(value)} ${currency}`).join(', ') || '0'} · marked equity change ${native ? `${money(run.equity_change)} ${quote}` : `$${money(run.equity_change)}` }. Carried holdings affect equity; this is not realized strategy profit.${hosted ? ' Alpaca order/run fee attribution is unavailable; posted fees are account-wide in Portfolio.' : ''}` : 'A new run begins on Start. Earlier runs remain in Activity; assessments are not fills.';
    $('hold-reasons').replaceChildren();
    for (const row of summary?.hold_reasons || []) {
      const li = document.createElement('li'); li.textContent = `${row.count} × ${row.reason}`; $('hold-reasons').append(li);
    }
    assessmentView.render(decision, state, events, definition);
    $('holdings').replaceChildren();
    if (state.settings.product === 'futures') {
      const ledger = state.futures;
      $('portfolio-label').textContent = `${state.mode === 'trading' ? 'Live' : 'Paper'} Futures · separate USD collateral / linear perpetuals`;
      if (ledger) {
        textRow($('holdings'), 'Collateral cash · USD', money(ledger.cash));
        for (const [pair, position] of Object.entries(ledger.positions)) if (Number(position.quantity) !== 0) textRow($('holdings'), pair, `${number(position.quantity)} contracts @ ${number(position.entry)}`);
        $('margin-info').textContent = `Fees ${money(ledger.fees)} USD · realized funding ${money(ledger.funding)} USD · local leverage cap ${state.settings.futures_leverage}×. Stop does not close positions.`;
      } else $('margin-info').textContent = 'Allocate a dedicated USD-only Futures wallet and explicitly arm live Futures.';
    } else if (state.settings.product === 'margin') {
      const ledger = state.margin;
      $('portfolio-label').textContent = 'Paper margin · simplified cross-collateral simulation';
      if (ledger) {
        textRow($('holdings'), 'Collateral cash · USD', money(ledger.cash));
        for (const [pair, position] of Object.entries(ledger.positions)) {
          if (Number(position.quantity) !== 0) textRow($('holdings'), pair, `${number(position.quantity)} @ ${number(position.entry)} · ${position.leverage}×`);
        }
        $('margin-info').textContent = `Trading/opening fees ${money(ledger.fees)} USD · funding ${money(ledger.funding)} USD`;
      }
    } else {
      $('portfolio-label').textContent = native ? `OKX ${state.environment} allocation in ${quote}; not total account assets. Pre-existing holdings stay unallocated; exact native balances and fees are retained.` : hosted ? `Alpaca hosted-paper bot allocation only, not full broker cash. ${state.broker_account ? '' : 'Awaiting Start validation; this does not fund or reset Alpaca.'}` : `${state.mode === 'trading' ? 'Live' : 'Paper'} bot allocation only; not your full Kraken account.`;
      for (const [asset, amount] of Object.entries(state.ledger?.balances || {})) if (Number(amount) !== 0) textRow($('holdings'), asset, native ? String(amount) : number(amount));
      const recovery = state.ledger?.recovery;
      if (recovery) textRow($('holdings'), `Protected reserve · ${state.settings.quote}`, money(recovery.reserved));
      $('margin-info').textContent = `Fees: ${Object.entries(state.ledger?.fees || {}).map(([a,v]) => `${native ? v : number(v)} ${a}`).join(', ') || 'none'}. Recovery: ${recovery?.recovered ? 'original recovered; reserve excluded from orders' : recovery?.pending ? 'raising cash' : state.settings.recover_initial ? 'waiting for >2× original equity' : 'disabled'}.`;
    }
    renderOrders();
    for (const event of events) plotFill(event);
  }
  function focusOrder(id, operation) {
    const buttons = [...$('orders').querySelectorAll('button')];
    (buttons.find(button => button.dataset.orderId === id && button.dataset.operation === operation && !button.disabled) || buttons.find(button => !button.disabled) || $('show-archived')).focus({preventScroll: true});
  }
  function renderOrders() {
    if (!state) return;
    const focused = $('orders').contains(document.activeElement) ? {...document.activeElement.dataset} : null;
    $('orders').replaceChildren();
    const archived = state.archived_orders || [];
    const orders = [...state.orders, ...($('show-archived').checked ? archived : [])].sort((a,b) => b.created-a.created || b.id.localeCompare(a.id));
    $('archived-count').textContent = `(${archived.length})`;
    $('orders-count').textContent = orders.length;
    $('orders-empty').hidden = orders.length > 0;
    for (const order of orders) {
      const row = document.createElement('tr');
      const values = [time(order.created), `${order.mode} / ${order.product || 'spot'}`, order.pair, order.side,
        order.externally_executed && order.broker_order_type === 'market' ? 'Market' : number(order.price), number(order.volume), number(order.filled), order.fee_reported === false ? (order.exchange?.startsWith('okx') ? 'Native evidence pending' : 'Account activities') : order.fees ? Object.entries(order.fees).map(([ccy, amount]) => `${amount} ${ccy}`).join(', ') || '0 · no executed fee' : `${number(order.fee)} ${order.quote}`, `${order.status}${order.externally_executed ? ' · manual sale' : ''}${order.archived ? ' · archived' : ''}`];
      for (const value of values) { const cell = document.createElement('td'); cell.textContent = value; row.append(cell); }
      row.title = `Client ID: ${order.client_id || order.id}${order.txid ? ` · ${order.exchange?.startsWith('okx') ? 'OKX' : order.exchange === 'alpaca' ? 'Alpaca' : 'Kraken'}: ${order.txid}` : ''}${order.externally_executed ? ' · Executed outside Kairos; explicitly reconciled' : ''}`;
      const actions = document.createElement('td'); actions.className = 'order-actions';
      if (order.mode === 'dry-run') {
        const archive = order.archived ? 'restore' : 'archive';
        for (const operation of [archive, 'delete']) {
          const button = document.createElement('button'), icon = document.createElement('span');
          const reason = order.history_actions ? order.history_actions[operation === 'delete' ? 'delete_reason' : 'archive_reason'] : 'Restart the updated backend to manage paper history';
          const label = `${operation[0].toUpperCase()+operation.slice(1)} paper order · ${order.pair} · ${time(order.created)}`;
          button.type = 'button'; button.className = 'order-action'; button.dataset.orderId = order.id; button.dataset.operation = operation;
          button.disabled = busy || !connected || !!reason;
          button.title = `${label}${reason ? ` — ${reason}` : operation === 'delete' ? ' — Permanent; balances are not reset' : ''}`;
          button.setAttribute('aria-label', button.title);
          icon.className = `icon icon-solid icon-${operation === 'delete' ? 'trash' : operation}`; icon.setAttribute('aria-hidden', 'true');
          icon.textContent = {archive: '▣', restore: '↶', delete: '×'}[operation]; button.append(icon);
          button.addEventListener('click', () => {
            if (operation === 'delete' && !confirm(`Permanently delete this PAPER ${order.side} order for ${order.pair} (${time(order.created)}) and its linked fill/order events? This cannot be undone. Balances, fees, P&L and live records will not change.`)) return;
            action('paper-order', {order_id: order.id, operation, confirmation: operation === 'delete' ? 'DELETE PAPER ORDER' : ''});
          });
          actions.append(button);
        }
      }
      row.append(actions); $('orders').append(row);
    }
    if (focused && !busy) focusOrder(focused.orderId, focused.operation);
  }
  $('show-archived').addEventListener('change', renderOrders);
  async function refreshHistory() {
    const generation = ++historyGeneration;
    const rows = await request('history');
    if (generation !== historyGeneration) return;
    const floor = Math.max(historyFloor, ...rows.map(event => event.id));
    const pending = events.filter(event => event.id > floor);
    events = []; $('activity').replaceChildren(); priceChart.fills = [];
    historyFloor = floor;
    for (const event of [...rows, ...pending]) addEvent(event, true);
    priceChart.draw();
  }
  function plotFill(event) {
    const d = event.data;
    if (event.kind !== 'fill' || !state || d.pair !== chartPair?.id || d.mode !== state.mode || (d.product || 'spot') !== state.settings.product || !(Number(d.volume) > 0)) return;
    priceChart.fill({id: event.id, time: d.exchange?.startsWith('okx') && d.source_time != null ? Number(d.source_time) : event.ts*1000, value: Number(d.cost)/Number(d.volume), side: d.side});
  }
  function addEvent(event, historical = false) {
    if (!event.id || (!historical && event.id <= historyFloor) || events.some(e => e.id === event.id)) return;
    events.push(event); events = events.slice(-200);
    plotFill(event);
    const li = document.createElement('li'), when = document.createElement('time'), kind = document.createElement('b'), detail = document.createElement('p');
    when.textContent = time(event.ts); kind.textContent = event.kind;
    const d = event.data;
    detail.textContent = d.message || d.reason || (event.kind === 'decision' ? `${d.mode} · ${decisionLabel(d).toUpperCase()} · ${d.deterministic ? 'rules' : `${(d.confidence*100).toFixed(1)}% confidence${d.action === 'hold' ? ' in no trade' : ''}`}${decisionContext(d) ? ` · ${decisionContext(d)}` : ''}` : event.kind === 'fill' ? `${d.mode} · ${d.side} ${number(d.volume)} · ${d.pair} · fee ${d.fee_reported === false ? (d.exchange?.startsWith('okx') ? 'native evidence pending' : 'see account activities') : d.exchange?.startsWith('okx') ? `${d.fee} ${d.fee_currency || ''}` : number(d.fee)}` : event.kind === 'order' ? `${d.mode} · ${d.side} ${d.pair} · ${d.status}` : event.kind === 'mode' ? `${d.mode} · ${d.running ? 'running' : 'paused'}` : JSON.stringify(d));
    li.append(when, kind, detail); $('activity').prepend(li);
    while ($('activity').children.length > 120) $('activity').lastChild.remove();
  }
  async function action(path, body = {}, refreshForm = false) {
    if (busy) return;
    const focusedAction = ['start', 'stop', 'restart'].includes(path) && document.activeElement === $(path);
    const focusedOrder = path === 'paper-order' && document.activeElement.dataset.orderId === body.order_id;
    busy = true; message('Working…');
    if (state) render(state);
    try {
      const next = await request(path, body);
      if (path === 'stop' && next.stop_recorded) { message(next.message); return; }
      if (path === 'reset-paper') equityChart.clear();
      render(next);
      if (refreshForm) loadForm();
      message(path === 'mode' ? `Execution mode: ${state.mode}. ${state.running ? 'Engine running.' : 'Press Start to run.'}` : 'Done.');
    } catch (error) {
      message(error.message);
      try { render(await request('state')); } catch { /* Keep existing state visibly disconnected. */ }
    } finally {
      busy = false; if (state) render(state);
      if (focusedOrder && (document.activeElement === document.body || document.activeElement.dataset.orderId === body.order_id)) focusOrder(body.order_id, body.operation);
      if (focusedAction && state && [document.body, $(path)].includes(document.activeElement)) {
        $(state.running ? 'stop' : state.error ? 'restart' : 'start').focus();
      }
    }
  }
  form.addEventListener('submit', event => {
    event.preventDefault();
    action('settings', settingsForm.values(state.settings), true);
  });
  $('new-program').addEventListener('click', () => {
    if (confirm('Create a new run using the SAVED strategy settings? This resets that run’s schedule/budget allowance, not balances or holdings. Existing history and today’s rebalance turnover remain. Review settings before pressing Start.')) action('reset-program', {confirmation: 'NEW STRATEGY RUN'});
  });
  $('close-futures').addEventListener('click', () => {
    if (confirm('Submit one bounded reduce-only order for the saved Futures market? The order cap and available liquidity may leave a residual position. Live mode sends a REAL order.')) action('close-futures', {confirmation: 'REDUCE FUTURES POSITION'});
  });
  $('exchange').addEventListener('change', () => {
    const exchange = $('exchange').value;
    if (!confirm(`Switch to ${exchange === 'okx-demo' ? 'OKX DEMO — virtual funds' : exchange === 'okx' ? 'OKX LIVE — real funds' : exchange === 'alpaca' ? 'Alpaca HOSTED PAPER' : 'Kraken'}? The current engine must be stopped, reconciled and flat. Settings, ledgers and order history stay separate. The selected exchange remains paused; no balances are moved.`)) { $('exchange').value = state.exchange; return; }
    action('exchange', {exchange, confirmation: 'SWITCH EXCHANGE'});
  });
  $('start').addEventListener('click', () => {
    if (OKXOperations.enabled(state)) { okx.open(state.settings.strategy === 'twap' ? 'twap' : 'strategy'); return; }
    if (state?.exchange === 'alpaca') {
      if (confirm('Start Alpaca HOSTED PAPER using SAVED settings? Orders go to Alpaca’s simulator, not local simulation or live trading. Use a dedicated unused paper account. GTC passive quotes are canceled locally and can stay working while Kairos is offline.')) action('start', {confirmation: 'START ALPACA PAPER'});
    } else action('start');
  });
  $('restart').addEventListener('click', () => {
    if (OKXOperations.enabled(state)) {
      if (confirm('Restart OKX feeds, cancel any previously owned working orders, and reconcile? Trading stays paused and unarmed. Original intents and holdings are retained; no finite run resumes.')) action('restart', {confirmation: 'RESTART ENGINE'});
      return;
    }
    const mode = state?.exchange === 'alpaca' ? 'Alpaca HOSTED PAPER trading (broker-side simulated orders)' : state?.mode === 'trading' ? 'LIVE trading with REAL funds' : 'paper trading';
    if (confirm(`Restart the stopped engine and resume ${mode} using SAVED settings? This refreshes market-data streams and repeats preflight checks. It does not reset holdings, risk limits, schedules or uncertain orders.`)) action('restart', {confirmation: state?.exchange === 'alpaca' ? 'RESTART ALPACA PAPER' : 'RESTART ENGINE'});
  });
  $('stop').addEventListener('click', () => action('stop'));
  $('quick-stop').addEventListener('click', () => action('stop'));
  $('reconcile').addEventListener('click', async () => {
    if (state?.exchange === 'alpaca') {
      if (busy) return;
      busy = true; render(state); message('Verifying the existing manual sale…');
      let body;
      try {
        const p = await request('reconcile');
        if (confirm(`Record the EXISTING manual sale of ${p.quantity} BTC?\nBroker order: ${p.broker_order_id}\nGross proceeds: ${p.gross_proceeds} USD\nVerified allocated cash: ${p.allocated_cash_after} USD\n\nNo order will be placed. Unclassified debits and fee reserves remain tracked. Trading stays paused and the failed qualification remains failed.`)) {
          body = {external_exit_order_id: p.broker_order_id, qualification_id: p.qualification_id, evidence_hash: p.evidence_hash, confirmation: 'ACKNOWLEDGE MANUAL QUALIFICATION EXIT'};
        } else message('Manual sale was not imported. Trading remains paused.');
      } catch (error) { message(error.message); }
      finally { busy = false; if (state) render(state); }
      if (body) await action('reconcile', body);
      if (document.activeElement === document.body) {
        const target = !$('reconcile').hidden ? $('reconcile') : document.querySelector('[data-settings-tab][aria-selected="true"]');
        target?.focus({preventScroll: true});
      }
      return;
    }
    const acknowledge = state?.cycle ? confirm('An interrupted arbitrage cycle may have left intermediate holdings. Have you reviewed the order records and balances? Acknowledging retains those holdings; it does not liquidate them.') : false;
    action('reconcile', {acknowledge});
  });
  $('reset').addEventListener('click', () => {
    if (confirm('Reset the selected PAPER portfolio and discard its simulated holdings? Historical events remain. This never resets live holdings.')) action('reset-paper');
  });
  $('mode').addEventListener('change', () => {
    const mode = $('mode').value;
    const derivative = state.settings.product === 'futures';
    const warning = derivative ? 'Enable REAL linear Futures trading? This uses a dedicated USD collateral wallet and can open shorts. Funding and liquidation can cause losses while paused. Confirm the saved notional caps and collateral allocation. Futures remain paused until you press Start.' : 'Enable REAL Kraken spot trading with the saved limits? If the engine is running, it will resume in live mode after reconciliation.';
    if (mode === 'trading' && !confirm(warning)) { $('mode').value = state.mode; return; }
    action('mode', {mode, confirmation: mode === 'trading' ? (derivative ? 'ENABLE LIVE FUTURES' : 'ENABLE LIVE TRADING') : ''});
  });
  function applyInterval(value) {
    if (!settingsSchema) return;
    $('candle-interval').value = String(value);
    if (priceChart.intervalMs === Number(value) * 60000) return;
    priceChart.setCandleInterval(Number(value));
    if (state) { updateChartHeading(); restartCandles(); }
  }
  DashboardPreferences.subscribe('candle_interval', applyInterval);
  $('candle-interval').addEventListener('change', async () => {
    const value = Number($('candle-interval').value); applyInterval(value);
    try { await DashboardPreferences.set('candle_interval', value); }
    catch { applyInterval(DashboardPreferences.get('candle_interval', 1)); }
  });
  function restoreChartMarket() {
    if (!state) return;
    const saved = DashboardPreferences.get(`chart_market:${state.exchange}`, null) || state.settings.pair;
    const pair = [...pairs, ...marketPicker.markets].find(item => item.id === saved);
    if (pair && pair.id !== chartPair?.id) { chartPair = pair; render(state); }
  }
  async function saveChartMarket(pair) {
    if (!state) return;
    try { await DashboardPreferences.set(`chart_market:${state.exchange}`, pair.id); restoreChartMarket(); }
    catch { /* The shared preference warning explains the failed save; keep the saved chart. */ }
  }
  for (const exchange of ['kraken', 'alpaca', 'okx', 'okx-demo']) DashboardPreferences.subscribe(`chart_market:${exchange}`, () => {
    if (state?.exchange === exchange) restoreChartMarket();
  });
  $('bot-market').addEventListener('click', () => {
    if (state) saveChartMarket(pairs.find(pair => pair.id === state.settings.pair) || {id: state.settings.pair, symbol: state.settings.pair});
  });
  setInterval(() => {
    updateFeeStatus();
    if (OKXOperations.enabled(state)) okx.buttons();
    const candleAge = Math.max(0, Date.now()/1000-candleReceived);
    $('candle-status').textContent = candleError || (candleReceived ? `${candleSource ? candleSource + ' · ' : ''}${candleAge > 15 ? 'STALE · ' : ''}Candles refreshed ${candleAge.toFixed(0)}s ago · latest candle may be forming` : 'Loading candles…');
    marketPicker.updateFreshness();
    const spotTicker = OKXOperations.enabled(state) || ['xstocks', 'futures'].includes(chartPair?.kind) ? null : tickers[symbol()];
    const ticker = [spotTicker, marketPicker.ticker(chartPair?.id)].filter(Boolean).sort((a, b) => b.received-a.received)[0];
    if (!ticker) { $('price').textContent = '—'; $('bid-ask').textContent = 'Waiting for prices'; $('feed-age').textContent = 'No market feed'; return; }
    const age = Math.max(0, (Date.now()/1000-ticker.received));
    $('feed-age').textContent = `${age > 30 ? 'STALE · ' : ''}${age.toFixed(0)}s ago`;
    $('price').textContent = number((Number(ticker.bid)+Number(ticker.ask))/2);
    $('bid-ask').textContent = `BID ${number(ticker.bid)}  /  ASK ${number(ticker.ask)}`;
  }, 500);
  async function boot() {
    await DashboardPreferences.ready.catch(() => {}); // Load trading status even if presentation storage is unavailable.
    [settingsSchema, pairs] = await Promise.all([request('settings-schema'), request('pairs')]);
    marketPicker.setExchange(settingsSchema.exchange || 'kraken');
    if (settingsSchema.exchange.startsWith('okx')) {
      okx.setPairs(pairs);
      const demo = settingsSchema.exchange === 'okx-demo';
      SettingsForm.choices($('mode'), demo ? {paper: 'OKX Demo — virtual funds'} : {trading: 'OKX Live — real funds'}, demo ? 'paper' : 'trading');
      SettingsForm.choices($('account-source'), settingsSchema.account_sources, 'okx-account');
      SettingsForm.choices($('market-kind'), {all:'Account-enabled spot',spot:'Crypto spot'}, 'all');
      $('account-source').parentElement.firstChild.textContent = 'OKX native assets · read-only';
      $('fees-heading').textContent = 'OKX account planning fees';
      $('market-search').placeholder = 'Search native instrument / spending currency';
      for (const [name, label] of Object.entries(settingsSchema.field_labels || {})) form.elements[name].closest('label').firstChild.textContent = label;
    } else if (settingsSchema.exchange === 'alpaca') {
      SettingsForm.choices($('mode'), {paper: 'Hosted paper · Alpaca'}, 'paper');
      SettingsForm.choices($('account-source'), settingsSchema.account_sources, 'alpaca-account');
      SettingsForm.choices($('market-kind'), {all: 'All products', spot: 'Crypto spot', equity: 'US stocks / ETFs · IEX'}, 'all');
      $('account-source').parentElement.firstChild.textContent = 'Hosted paper data · read-only';
      $('fees-heading').textContent = 'Alpaca planning fee estimates';
      $('market-search').placeholder = 'Search BTC, AAPL or a company';
      document.querySelector('[data-sort="last"]').firstChild.textContent = 'Mid quote ';
      for (const [name, label] of Object.entries(settingsSchema.field_labels || {})) form.elements[name].closest('label').firstChild.textContent = label;
    }
    settingsForm = new SettingsForm(form, settingsSchema, pairs);
    settingsHelp = new SettingsHelp($('settings-panel'), form, settingsSchema);
    SettingsForm.choices($('candle-interval'), settingsSchema.fields.candle_minutes.choices, String(DashboardPreferences.get('candle_interval', 1)));
    priceChart.intervals = Object.keys(settingsSchema.fields.candle_minutes.choices).map(Number);
    applyInterval(Number($('candle-interval').value));
    strategyMarketPicker.setPairs(pairs);
    const initial = await request('state');
    chartPair = pairs.find(pair => pair.id === DashboardPreferences.get(`chart_market:${initial.exchange}`, null));
    render(initial);
    request('asset-names').then(catalog => { assetNames = catalog.names || {}; updateChartHeading(); }).catch(() => { /* Native tickers remain truthful without optional display metadata. */ });
    marketPicker.poller.start();
    await refreshHistory();
    const stream = new EventSource('/api/events');
    stream.onopen = async () => {
      connected = true; showConnection('connected');
      try { render(await request('state')); await refreshHistory(); }
      catch (error) { message(error.message); }
    };
    stream.onerror = () => { connected = false; showConnection('reconnecting'); if (state) render(state); };
    stream.addEventListener('state', event => render(JSON.parse(event.data)));
    stream.addEventListener('ticker', event => { const ticker = JSON.parse(event.data); tickers[ticker.symbol] = ticker; });
    stream.addEventListener('feed', () => { $('feed-age').textContent = 'Market feed reconnecting'; });
    for (const kind of ['decision','order','fill','account-fee','account-read','operating-state','scheduled-recovery','candidate','qualification','data-wait','engine-error','skip','cycle','liquidation','recovery','mode','settings','system','program','okx-operation','request-error']) stream.addEventListener(kind, event => addEvent(JSON.parse(event.data)));
  }
  boot().catch(async error => {
    message(`Unable to initialize: ${error.message}. Reload after checking the server.`); showConnection('disconnected');
    try {
      const control = await request('control');
      if (control.separate_worker && control.stop_available) {
        csrf = control.csrf; separateWorker = true;
        if (!state) { $('mode-badge').textContent = 'Mode unavailable'; $('mode-badge').classList.remove('live'); }
        $('quick-stop').hidden = false; $('quick-stop').disabled = false;
        message('Trading worker unavailable or reconciling. Stop still records a durable revocation. Reload when the worker is ready.');
      }
    } catch { /* An unavailable gateway cannot acknowledge Stop. Never claim success. */ }
  });
})();
