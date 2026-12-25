// After-Action Review — exercise timeline / replay (#111).
// CSP-safe Alpine (strict script-src 'self'): registered under alpine:init, spreads
// DT.uiHelpers, and keeps every `?.`/compound expression in a getter/method since the
// CSP interpreter cannot evaluate them inside directives.
document.addEventListener('alpine:init', () => {
  const STATE_LABELS = {
    'exercise.start': 'Exercise started',
    'exercise.pause': 'Exercise paused',
    'exercise.resume': 'Exercise resumed',
    'exercise.complete': 'Exercise completed',
  };
  const ACTION_STATES = {
    identified: 'Identified', in_progress: 'In progress', closed: 'Closed', validated: 'Validated',
  };
  const KIND_LABELS = {
    inject_released: 'Inject',
    inject_resolved: 'Resolution',
    response: 'Response',
    communication: 'Comms',
    comment: 'Comment',
    state_change: 'Lifecycle',
  };

  Alpine.data('afterActionReview', (exerciseId) => ({
    ...DT.uiHelpers,
    loading: true,
    error: '',
    exercise: null,
    events: [],
    userMap: {},
    scenarioDebrief: '',
    debriefNotes: '',
    debriefSaving: false,
    debriefSaved: false,
    savedNotes: '',
    savedTimer: null,
    destroyed: false,
    actions: [],
    owners: [],
    retests: [],
    actionsReady: false,
    actionFilter: 'all',
    actionDraft: null,
    actionSaving: false,
    actionError: '',
    actionNotice: '',
    historyId: null,
    historyRows: [],
    historyNotice: '',
    historyRequest: 0,

    async init() {
      await this.load();
      if (!this.destroyed && this.exercise?.started_at) await this.loadActions();
    },

    destroy() {
      this.destroyed = true;
      clearTimeout(this.savedTimer);
    },

    async load() {
      this.loading = true;
      const [er, ur, tr, dr] = await Promise.all([
        apiFetch(`/exercises/${exerciseId}`),
        apiFetch('/users'),
        apiFetch(`/exercises/${exerciseId}/timeline`),
        apiFetch(`/exercises/${exerciseId}/debrief`),
      ]);
      if (er && er.ok) this.exercise = await er.json();
      // /users is facilitator-visible; build id → display name for attribution.
      if (ur && ur.ok) {
        const users = await ur.json();
        this.userMap = Object.fromEntries(users.map(u => [u.id, u.display_name || u.email]));
      }
      if (tr && tr.ok) this.events = await tr.json();
      else this.error = 'Could not load the timeline.';
      if (dr && dr.ok) {
        const d = await dr.json();
        this.scenarioDebrief = d.scenario_debrief_notes || '';
        this.savedNotes = d.debrief_notes || '';
        this.debriefNotes = this.savedNotes;
      }
      this.loading = false;
    },

    get hasScenarioDebrief() { return !!this.scenarioDebrief; },

    async saveDebrief() {
      if (this.debriefSaving) return;
      const notes = this.debriefNotes;
      this.debriefSaving = true;
      this.debriefSaved = false;
      const r = await apiFetch(`/exercises/${exerciseId}`, {
        method: 'PUT',
        body: JSON.stringify({ debrief_notes: notes }),
      });
      if (this.destroyed) return;
      this.debriefSaving = false;
      if (r && r.ok) {
        this.savedNotes = notes;
        this.debriefSaved = true;
        clearTimeout(this.savedTimer);
        this.savedTimer = setTimeout(() => { this.debriefSaved = false; }, 2500);
      } else {
        this.error = 'Could not save debrief notes.';
      }
    },

    // Action reads never reload the timeline or replace unsaved facilitator notes.
    get actionsPath() { return `/exercises/${exerciseId}/actions`; },
    get hasStarted() { return !!this.exercise?.started_at; },
    get canUseNotes() {
      return this.savedNotes.trim() && this.savedNotes === this.debriefNotes && !this.debriefSaving;
    },
    get canValidate() {
      const saved = this.actions.find(row => row.id === this.actionDraft?.id);
      return (saved?.status === 'closed' && !this.restrictedRetest) || saved?.status === 'validated';
    },
    get restrictedRetest() {
      const id = this.actionDraft?.retest_exercise_id;
      return !!id && !this.retests.some(run => run.id === id);
    },
    get actionRetests() {
      if (!this.restrictedRetest) return this.retests;
      return [{id: this.actionDraft.retest_exercise_id, title: 'Saved reference only'}, ...this.retests];
    },
    get visibleActions() {
      if (this.actionFilter === 'overdue') return this.actions.filter(a => a.overdue);
      if (this.actionFilter === 'blocked') return this.actions.filter(a => a.blocker);
      return this.actions;
    },
    actionStatus(status) { return ACTION_STATES[status]; },
    async loadActions() {
      const data = await readJson(await apiFetch(this.actionsPath));
      if (this.destroyed) return;
      this.actionsReady = !!data;
      if (!data) {
        this.actionNotice = 'Could not load improvement actions.';
        return;
      }
      this.actions = data.actions;
      this.owners = data.owners;
      this.retests = data.retests;
      this.actionNotice = '';
    },
    startAction(source, inject = null) {
      if (this.actionDraft || !this.actionsReady) return;
      if (source === 'debrief' && !this.canUseNotes) return;
      const fromNotes = source === 'debrief';
      this.openAction({
        source, source_inject_id: inject?.inject_id ?? null,
        source_label: inject ? inject.title : (fromNotes ? 'Facilitator notes' : 'After-action report'),
        source_excerpt: fromNotes ? Array.from(this.savedNotes.trim()).slice(0, 500).join('') : '',
        title: '', owner_id: '', due_date: '', priority: 'normal', objective: '', evidence: '',
      });
    },
    openAction(action) {
      if (this.actionDraft || !this.actionsReady) return;
      this.actionError = '';
      this.actionNotice = '';
      this.actionDraft = {
        ...action, owner_id: action.owner_active === false ? '' : action.owner_id,
        retest_exercise_id: action.retest_exercise_id ?? '',
      };
      this.$nextTick(() => (this.$refs.actionExcerpt || this.$refs.actionTitle)?.focus());
    },
    closeAction() {
      this.actionDraft = null;
      this.actionError = '';
      this.$nextTick(() => this.$refs.actionsHeading?.focus());
    },
    async saveAction() {
      if (!this.actionDraft || this.actionSaving) return;
      const d = this.actionDraft;
      const body = {
        title: d.title.trim(), owner_id: Number(d.owner_id), due_date: d.due_date,
        priority: d.priority, objective: d.objective?.trim() || null, evidence: d.evidence?.trim() || null,
      };
      if (d.id) {
        Object.assign(body, {
          revision: d.revision, status: d.status, blocker: d.blocker?.trim() || null,
          retest_exercise_id: Number(d.retest_exercise_id) || null,
          retest_outcome: d.retest_outcome?.trim() || null,
        });
      } else {
        body.source = d.source;
        body.source_inject_id = d.source_inject_id;
        body.source_excerpt = d.source_excerpt.trim() || null;
      }
      this.actionSaving = true;
      this.actionError = '';
      try {
        const r = await apiFetch(d.id ? this.actionsPath + '/' + d.id : this.actionsPath, {
          method: d.id ? 'PUT' : 'POST', body: JSON.stringify(body),
        });
        if (this.destroyed) return;
        if (r?.status === 409) {
          this.historyId = null;
          this.actionFilter = 'all';
          await this.loadActions();
          this.actionError = this.actionsReady
            ? 'Action changed. Your draft is intact. Compare the latest entry below, then cancel and edit again.'
            : 'Action changed. Could not refresh the register. Your draft is intact.';
          return;
        }
        if (r?.status === 422) {
          this.actionError = d.id
            ? 'Check the owner, evidence and status. Enter both a retest exercise and outcome, or neither.'
            : 'Check the title, owner, due date and any excerpt from saved notes.';
          return;
        }
        const saved = await readJson(r);
        if (this.destroyed) return;
        if (!saved) {
          this.actionError = 'Could not confirm the save. Your draft is intact.';
          return;
        }
        this.actions = [saved, ...this.actions.filter(a => a.id !== saved.id)];
        this.actionFilter = 'all';
        this.historyId = null;
        this.actionNotice = d.id ? 'Action saved.' : 'Action created.';
        this.closeAction();
      } finally {
        this.actionSaving = false;
        if (this.actionError) this.$nextTick(() => this.$refs.actionError?.focus());
      }
    },
    async toggleHistory(id) {
      const request = ++this.historyRequest;
      this.historyId = this.historyId === id ? null : id;
      this.historyRows = [];
      if (!this.historyId) return;
      this.historyNotice = 'Loading history…';
      const rows = await readJson(await apiFetch(`${this.actionsPath}/${id}/history`));
      if (this.destroyed || request !== this.historyRequest || this.historyId !== id) return;
      this.historyNotice = rows ? '' : 'Could not load history.';
      this.historyRows = rows || [];
    },

    // Shell getters (CSP: no `?.` in directives).
    get exState() { return this.exercise ? this.exercise.state : ''; },
    get exTitle() { return (this.exercise && this.exercise.title) || '…'; },
    get exId() { return this.exercise ? 'EX-' + this.padId(this.exercise.id, 3) : ''; },
    get facilitateHref() { return '/exercises/' + exerciseId + '/facilitate'; },
    get reportHref() { return '/exercises/' + exerciseId + '/report'; },
    get reportMdHref() { return '/api/exercises/' + exerciseId + '/report.md'; },
    get isEmpty() { return !this.loading && this.events.length === 0; },

    userName(id) {
      if (id === null || id === undefined) return 'system';
      return this.userMap[id] || ('User #' + id);
    },
    teamsLabel(teams) {
      if (!teams || teams.length === 0) return 'All teams';
      return teams.join(', ');
    },

    scenarioTimeLabel(ev) {
      const offset = this.fmtScenarioTime(ev.scenario_time_offset_minutes);
      return offset ? 'Scenario ' + offset : '';
    },
    kindLabel(ev) {
      if (ev.kind === 'state_change') return 'Lifecycle';
      return KIND_LABELS[ev.kind] || ev.kind;
    },
    kindDotStyle(ev) {
      const map = {
        inject_released: 'var(--accent)',
        inject_resolved: 'var(--c-success, #2f7d54)',
        response: 'var(--ink-soft)',
        communication: 'var(--c-warn)',
        comment: 'var(--ink-soft)',
        state_change: 'var(--accent-deep)',
      };
      return 'background:' + (map[ev.kind] || 'var(--ink-soft)');
    },

    eventTitle(ev) {
      switch (ev.kind) {
        case 'inject_released': return 'Inject released — ' + (ev.title || '');
        case 'inject_resolved': return 'Inject resolved — ' + (ev.title || '');
        case 'response': return 'Response from ' + this.userName(ev.user_id);
        case 'communication': return this.commTitle(ev);
        case 'comment': return 'Comment by ' + this.userName(ev.user_id);
        case 'state_change': return STATE_LABELS[ev.action] || ev.action || 'State change';
        default: return ev.kind;
      }
    },
    commTitle(ev) {
      const dir = ev.direction === 'inbound' ? 'Inbound' : 'Outbound';
      return dir + ' comms — ' + (ev.subject || '');
    },
    eventMeta(ev) {
      switch (ev.kind) {
        case 'inject_released':
          return this.teamsLabel(ev.target_teams) + ' · released by ' + this.userName(ev.released_by);
        case 'inject_resolved':
          return (ev.group_id || 'Shared path') + ' · resolved by ' + this.userName(ev.resolved_by);
        case 'communication': {
          const who = ev.external_entity ? (' · ' + ev.external_entity) : '';
          return this.teamsLabel(ev.visible_to_teams) + who;
        }
        case 'state_change':
          return 'by ' + this.userName(ev.actor_id);
        case 'response':
          return ev.selected_option ? ('Selected: ' + ev.selected_option) : '';
        default:
          return '';
      }
    },
    // Body text shown for events that carry free text.
    eventBody(ev) {
      if (ev.kind === 'response' || ev.kind === 'comment') return ev.content || '';
      return '';
    },
    hasBody(ev) { return !!this.eventBody(ev); },

    // Decision-quality pill (responses only).
    hasQuality(ev) { return ev.kind === 'response' && !!ev.decision_quality; },
    qualityClass(q) {
      const map = { good: 'bg-st-active', adequate: 'bg-st-paused', poor: 'bg-st-completed' };
      return 'pill mono ' + (map[q] || '');
    },
  }));
});
