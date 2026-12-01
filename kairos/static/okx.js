/* Explicit finite-run consent only. No credentials or client-side monetary arithmetic. */
class OKXOperations {
  static enabled(state) { return ['okx', 'okx-demo'].includes(state?.exchange); }
  available(kind) {
    if (kind === 'execution_cycle') return !['fib-meta', 'vwap-meta'].includes(this.state?.settings?.strategy);
    if (kind === 'twap') return this.state?.settings?.strategy === 'twap';
    return ['strategy', 'ai_week'].includes(kind) && this.state?.environment === 'demo' && this.state.settings?.strategy === 'fib-meta';
  }
  constructor(request, render, message) {
    this.request = request; this.renderState = render; this.message = message;
    this.$ = id => document.getElementById(`okx-${id}`);
    this.dialog = this.$('dialog'); this.pending = false; this.proposal = null;
    this.$('open').addEventListener('click', () => this.open('execution_cycle'));
    this.$('close').addEventListener('click', () => this.dialog.close());
    this.$('kind').addEventListener('change', () => {
      if (this.$('kind').value === 'ai_week') {
        if (!this.state?.ledger) this.$('allocation').value = '100';
        this.$('duration').value = '604800'; this.$('budget').value = '1000';
        this.$('max-orders').value = '100';
      }
      this.changed();
    });
    for (const input of this.$('inputs').querySelectorAll('input, select')) input.addEventListener('input', () => this.changed());
    this.$('confirmation').addEventListener('input', () => this.buttons());
    this.$('preview').addEventListener('click', () => this.preview());
    this.$('authorize').addEventListener('click', () => this.authorize());
    // Independent of an in-flight preview/authorization: Stop must remain reachable.
    this.$('dialog-stop').addEventListener('click', async () => {
      this.proposal = null; this.buttons();
      try { this.renderState(await this.request('stop', {})); }
      catch (error) { this.$('status').textContent = error.message; }
    });
  }
  setPairs(pairs) {
    const chosen = this.$('pair').value;
    const option = (value, label) => { const row = document.createElement('option'); row.value = value; row.textContent = label; return row; };
    const markets = [...pairs].sort((a, b) => Number(b.base === 'BTC') - Number(a.base === 'BTC') || a.symbol.localeCompare(b.symbol));
    this.$('pair').replaceChildren(option('', 'Choose an account-enabled instrument / currency…'), ...markets.map(p => option(p.id, p.name || p.symbol)));
    this.$('pair').value = markets.some(p => p.id === chosen) ? chosen : '';
  }
  showError(message) {
    const status = this.$('status');
    status.textContent = message;
    status.focus({preventScroll: true});
    status.scrollIntoView({block: 'center'});
  }
  changed() {
    this.proposal = null; this.$('confirmation').value = '';
    this.$('preview-data').textContent = '';
    this.$('status').textContent = 'Not authorized. Run a new read-only preflight after changing terms.';
    this.buttons();
  }
  buttons() {
    const locked = this.pending || Boolean(this.state?.running);
    for (const input of this.$('inputs').querySelectorAll('input, select')) input.disabled = locked;
    this.$('confirmation').disabled = locked;
    this.$('open').disabled = locked || !this.connected || !this.available('execution_cycle');
    this.$('open').title = this.available('execution_cycle') ? '' : 'Select and save TWAP to preview an execution diagnostic; Meta positions require their own authorization.';
    const cycle = this.$('kind').value === 'execution_cycle';
    const weekly = this.$('kind').value === 'ai_week';
    const strategy = weekly || this.$('kind').value === 'strategy';
    for (const label of this.dialog.querySelectorAll('[data-okx-cycle]')) label.hidden = !cycle;
    for (const label of this.dialog.querySelectorAll('[data-okx-budget]')) label.hidden = !cycle && !strategy;
    for (const label of this.dialog.querySelectorAll('[data-okx-strategy]')) label.hidden = !strategy;
    this.$('duration').max = weekly ? '604800' : strategy ? '86400' : '900';
    this.$('duration').readOnly = weekly;
    for (const option of this.$('kind').children) option.disabled = !this.available(option.value);
    this.$('allowance-label').hidden = !cycle || this.state?.environment !== 'demo';
    this.$('preview').disabled = locked || !this.connected || !this.available(this.$('kind').value);
    this.$('authorize').disabled = locked || !this.connected || !this.available(this.proposal?.kind) || !this.proposal?.write_gate || this.$('confirmation').value !== this.proposal?.confirmation || Date.now()/1000 >= (this.proposal?.expires_at || 0);
    this.$('dialog-stop').disabled = !this.connected;
  }
  render(state, connected) {
    this.state = state; this.connected = connected;
    const enabled = OKXOperations.enabled(state);
    this.$('open').hidden = this.$('evidence').hidden = !enabled;
    if (!enabled) return;
    this.$('open').disabled = !connected || state.running;
    this.$('title').textContent = state.environment === 'demo' ? 'OKX Demo — virtual funds' : 'OKX Live — real funds';
    this.$('notice').textContent = `${state.credentials_configured ? 'Credentials configured privately' : 'Credentials missing; see docs/exchanges/okx.md for private setup'}. Write gate ${state.write_gate ? 'enabled' : 'disabled'}; ${state.armed ? 'finite permission active' : 'unarmed'}. Account ${state.account_identity || 'unbound — preflight required'}. ${state.market_data?.status || 'Data unavailable'}. Monetary amounts use the selected asset, never interchangeable USD/stablecoin balances.`;
    this.$('result').textContent = state.execution_cycle ? JSON.stringify({original_run: state.execution_cycle, latest_run_execution: state.execution_cycle_evidence, current_owned_balances: state.ledger?.balances, latest_account_reconciliation: state.reconciliation}, null, 2) : 'Not run / authorization required. Mocks and quotes do not establish hosted execution.';
    this.buttons();
  }
  open(kind) {
    if (!OKXOperations.enabled(this.state) || this.pending || !this.available(kind)) return;
    this.$('kind').value = kind;
    if (!this.$('pair').value) this.$('pair').value = this.state.settings.pair;
    if (this.state.ledger) this.$('allocation').value = this.state.ledger.initial;
    this.$('allocation').readOnly = Boolean(this.state.ledger);
    this.changed();
    this.dialog.showModal();
    this.$('pair').focus();
  }
  async preview() {
    if (this.pending) return;
    if (!this.$('pair').value) { this.$('status').textContent = 'Choose the exact instrument and spending currency; no substitute is selected.'; return; }
    for (const input of this.$('inputs').querySelectorAll('input')) {
      if (!input.closest('label').hidden && !input.reportValidity()) return;
    }
    const cycle = this.$('kind').value === 'execution_cycle';
    const kind = this.$('kind').value;
    if (!this.available(kind)) { this.$('status').textContent = kind === 'execution_cycle' ? 'Execution diagnostics are unavailable with a Meta strategy selected.' : 'Fibonacci requires saved Fibonacci settings on OKX Demo. Finite TWAP requires saved TWAP settings.'; return; }
    const weekly = kind === 'ai_week';
    const body = {kind: weekly ? 'strategy' : kind, ...(weekly ? {ai_week:true} : {}), pair: this.$('pair').value, allocation: this.$('allocation').value};
    if (cycle) Object.assign(body, {budget: this.$('budget').value, buy_ceiling: this.$('buy').value, sell_floor: this.$('sell').value, max_exit_attempts: Number(this.$('exits').value), duration_seconds: Number(this.$('duration').value), demo_fee_allowance_bps: this.state.environment === 'demo' ? this.$('allowance').value : null});
    if (body.kind === 'strategy') Object.assign(body, {budget: this.$('budget').value, buy_ceiling: this.$('buy').value, sell_floor: this.$('sell').value, max_orders: Number(this.$('max-orders').value), duration_seconds: Number(this.$('duration').value)});
    this.pending = true; this.proposal = null;
    this.$('preview-data').textContent = ''; this.$('confirmation').value = ''; this.buttons();
    this.$('status').textContent = 'Read-only preflight; a fresh USD reference may take up to 75 seconds. Stop cancels the wait. No orders are authorized.';
    try {
      const response = await this.request('okx-preview', body);
      this.renderState(response.state);
      this.proposal = response.preview;
      const keys = ['strategy','meta_terms','ai_week','legacy_dust','protocol','markets','max_orders','opening_owned_balances','execution_policy','budget_policy','kind','environment','account','instrument','spending_currency','allocation','budget','quantity','fee_bps','fee_source','venue_limit_preview','buy_ceiling','sell_floor','price_check','slippage_bps','attempts','duration_seconds','dust_policy','write_gate','confirmation'];
      this.$('preview-data').textContent = JSON.stringify(Object.fromEntries(keys.map(k => [k, this.proposal[k]])), null, 2);
      this.$('confirmation').value = '';
      this.$('confirmation').placeholder = this.proposal.confirmation;
      this.$('status').textContent = `Preflight completed; no orders submitted. Expires ${new Date(this.proposal.expires_at * 1000).toLocaleTimeString()}. Type the exact confirmation to authorize only these terms.${this.proposal.kind === 'twap' ? ' This does not reserve a price. Each window checks the unchanged limit again; a price-blocked window is skipped without retry.' : ''}${this.proposal.write_gate ? '' : ' Server write gate is disabled.'}`;
    } catch (error) { this.showError(error.message); }
    finally { this.pending = false; this.buttons(); }
  }
  async authorize() {
    if (this.$('authorize').disabled || !this.proposal) return;
    const proposal = this.proposal;
    this.pending = true; this.buttons();
    this.$('status').textContent = 'Rechecking this one-use authorization. Stop remains available.';
    try {
      this.renderState(await this.request('okx-authorize', {preview_id: proposal.id, confirmation: this.$('confirmation').value}));
      this.proposal = null;
      this.$('confirmation').value = '';
      this.dialog.close();
      this.$('evidence').open = true;
      this.message('Finite permission issued. Inspect execution evidence; order acceptance is not a successful cycle.');
    } catch (error) {
      this.proposal = null; this.$('confirmation').value = '';
      let detail = error.message;
      try { this.renderState(await this.request('state', undefined, AbortSignal.timeout(5000))); }
      catch { detail += ' Current state could not be refreshed. Inspect the run before requesting another preview; authorization was not retried.'; }
      this.showError(detail);
    }
    finally { this.pending = false; this.buttons(); }
  }
}
window.OKXOperations = OKXOperations;
