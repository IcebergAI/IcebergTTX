// After-action report — print-friendly view + optional LLM executive summary (#113).
// CSP-safe Alpine: registered under alpine:init, spreads DT.uiHelpers, all compound
// logic in getters/methods.
document.addEventListener('alpine:init', () => {
  const QUALITY_LABEL = { good: 'Good', adequate: 'Adequate', poor: 'Poor' };

  Alpine.data('afterActionReport', (exerciseId) => ({
    ...DT.uiHelpers,
    loading: true,
    error: '',
    report: null,
    // summary state
    available: false,
    summary: null,
    summaryText: '',
    summaryDrafting: false,
    draftTimeout: null,
    draftNotice: '',
    summarySaving: false,
    summarySaved: false,
    summarySavedTimeout: null,
    // ws lifecycle (managed by DT.connectExerciseWs)
    ws: null,
    disconnectWs: null,
    wsTransition: null,
    wsConnected: false,
    wsAccessDenied: false,
    pingInterval: null,
    reconnectTimeout: null,
    destroyed: false,

    async init() {
      await this.load();
      if (!this.destroyed) this.connectWs();
    },

    async load(current = () => !this.destroyed) {
      const previous = this.summary;
      const [rr, sr] = await Promise.all([
        apiFetch(`/exercises/${exerciseId}/report`),
        apiFetch(`/exercises/${exerciseId}/report/summary`),
      ]);
      const report = rr?.ok ? await rr.json() : null;
      const state = sr?.ok ? await sr.json() : null;
      if (!current()) return;
      if (report) {
        if (!this.report) this.error = '';
        this.report = report;
      } else if (!this.report) this.error = 'Could not load the report.';
      if (state && this.summary === previous) this.applySummaryState(state);
      this.loading = false;
    },

    applySummaryState(state) {
      this.available = state.available;
      if (state.summary || !this.summary) this.applySummary(state.summary);
      if (!this.available && this.summaryDrafting) this.finishDraft('AI drafting is unavailable.');
    },

    applySummary(summary) {
      // The server stamps each generation in UTC. A delayed event must not replace a newer one.
      if (summary && this.summary && summary.generated_at < this.summary.generated_at) return;
      // Keep edits made before or during reconnect, including a cleared draft.
      if (this.summaryText === (this.summary?.summary_text ?? '')) {
        this.summaryText = summary?.summary_text ?? '';
      }
      if (summary?.generated_at && summary.generated_at !== this.summary?.generated_at) {
        this.finishDraft();
      }
      this.summary = summary;
    },

    connectWs() {
      DT.connectExerciseWs(exerciseId, this, {
        onOpen: current => this.load(current),
        onMessage: (msg) => {
          if (msg.type === 'summary_ready') this.applySummary(msg.payload);
        },
      });
    },

    // ── Header getters ──
    get ex() { return this.report ? this.report.exercise : null; },
    get exTitle() { return this.report ? this.report.exercise.title : '…'; },
    get exId() { return this.report ? 'EX-' + this.padId(this.report.exercise.id, 3) : ''; },
    get reviewHref() { return '/exercises/' + exerciseId + '/review'; },
    get markdownHref() { return '/api/exercises/' + exerciseId + '/report.md'; },

    // ── Section presence ──
    get hasInjects() { return !!(this.report && this.report.injects.length); },
    get hasComms() { return !!(this.report && this.report.communications.length); },
    get hasDebrief() {
      if (!this.report) return false;
      const d = this.report.debrief;
      return !!(d.scenario_debrief_notes || d.debrief_notes);
    },
    get actionGroups() {
      const actions = this.report?.actions;
      if (!actions?.length) return [];
      return [
        ['identified', 'Identified'],
        ['in_progress', 'In progress'],
        ['closed', 'Closed'],
        ['validated', 'Validated'],
      ].map(([status, label]) => ({
        status, label, items: actions.filter(action => action.status === status),
      }));
    },
    get teamsLabel() {
      if (!this.report) return '—';
      const teams = this.report.teams.map(t => `${t.label} (${t.participant_count})`);
      if (this.report.unassigned_participant_count) {
        teams.push(`Unassigned / other (${this.report.unassigned_participant_count})`);
      }
      return teams.join(', ') || '—';
    },

    // ── Summary ──
    get hasSummary() { return !!this.summary; }, // a drafted/edited summary exists
    get showSummarySection() {
      return this.available || this.hasSummary || !!this.summaryText || !!this.draftNotice;
    },
    qualityLabel(q) { return QUALITY_LABEL[q] || q; },
    qualityClass(q) {
      const map = { good: 'bg-st-active', adequate: 'bg-st-paused', poor: 'bg-st-completed' };
      return 'pill mono ' + (map[q] || '');
    },
    teamsFor(teams) {
      if (!teams || !teams.length) return 'All teams';
      return teams.join(', ');
    },

    finishDraft(notice = '') {
      clearTimeout(this.draftTimeout);
      this.draftTimeout = null;
      this.summaryDrafting = false;
      this.draftNotice = notice;
    },

    async checkDraft(timer) {
      // The API exposes the saved summary, not job status. Check once, never requeue.
      if (this.draftTimeout !== timer) return;
      let state;
      try {
        const r = await apiFetch(`/exercises/${exerciseId}/report/summary`, {
          signal: AbortSignal.timeout(10000),
        });
        state = await readJson(r);
      } catch { /* A failed or unsupported status check still releases the draft button. */ }
      if (this.draftTimeout !== timer) return;
      if (state) this.applySummaryState(state);
      if (this.summaryDrafting) {
        this.finishDraft('No new summary confirmed. Drafting may still be running. '
          + 'Trying again may start another AI request.');
      }
    },

    async draftSummary() {
      if (this.destroyed || !this.available || this.summaryDrafting || this.summarySaving) return;
      if (this.draftNotice && !confirm(
        'The previous draft may still be running. Start another AI request?',
      )) return;
      this.summaryDrafting = true;
      this.draftNotice = '';
      this.error = '';
      // A minute is a status check, not the provider timeout.
      const timer = setTimeout(() => this.checkDraft(timer), 60000);
      this.draftTimeout = timer;
      const r = await apiFetch(`/exercises/${exerciseId}/report/summary`, { method: 'POST' });
      if (this.draftTimeout !== timer) return;
      if (r?.status === 409) {
        this.available = false;
        this.finishDraft('AI drafting is unavailable.');
      } else if (!r?.ok) {
        this.finishDraft('Could not confirm the AI summary request.');
      }
    },

    async saveSummary() {
      this.summarySaving = true;
      this.summarySaved = false;
      const r = await apiFetch(`/exercises/${exerciseId}/report/summary`, {
        method: 'PATCH',
        body: JSON.stringify({ summary_text: this.summaryText }),
      });
      this.summarySaving = false;
      if (r && r.ok) {
        this.summary = await r.json();
        if (this.destroyed) return;
        this.summarySaved = true;
        clearTimeout(this.summarySavedTimeout);
        this.summarySavedTimeout = setTimeout(() => { this.summarySaved = false; }, 2500);
      } else {
        this.error = 'Could not save the summary.';
      }
    },

    printReport() { window.print(); },

    destroy() {
      this.destroyed = true;
      this.finishDraft();
      clearTimeout(this.summarySavedTimeout);
      this.disconnectWs?.();
    },
  }));
});
