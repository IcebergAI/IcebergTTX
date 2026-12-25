// Exercise page components — registered via Alpine.data (strict CSP, #77).

document.addEventListener('alpine:init', () => {
  // Resolve bodies before checking socket ownership, so no late JSON parse
  // can overwrite a frame received while the reads were in flight.
  async function snapshot(path) {
    const r = await apiFetch(path);
    return { status: r?.status, data: await readJson(r) };
  }

  Alpine.data('exerciseList', (showCreate = false) => ({
    ...DT.uiHelpers,
    ...DT.dialogHelpers,
    loading: true,
    exercises: [],
    scenarios: [],
    isF: false,
    showCreate,
    newTitle: '',
    newScenarioId: '',
    newLlmEnabled: false,
    creating: false,
    createError: '',
    transitionError: '',
    agenda: {},

    async init() {
      const me = await apiFetch('/auth/me');
      if (!me) return;
      const meData = await readJson(me);
      if (!meData) return;
      this.isF = meData.role === 'facilitator';

      const [er, sr, agenda] = await Promise.all([
        apiFetch('/exercises'),
        this.isF ? apiFetch('/scenarios') : Promise.resolve(null),
        this.isF ? apiFetch('/preparation/agenda').catch(() => null) : Promise.resolve(null),
      ]);
      if (agenda?.ok) {
        const items = await readJson(agenda, []);
        this.agenda = Object.fromEntries(items.map(item => [item.exercise_id, item]));
      }
      if (er && er.ok) this.exercises = await readJson(er, []);
      if (sr && sr.ok) this.scenarios = await readJson(sr, []);
      this.loading = false;
      if (this.showCreate) this.focusDialog('createTitle');
    },

    async load() {
      const r = await apiFetch('/exercises');
      if (r && r.ok) this.exercises = await readJson(r, []);
    },

    openCreate() {
      this.showCreate = true;
      this.focusDialog('createTitle');
    },

    closeCreate() {
      this.showCreate = false;
      this.restoreDialogFocus();
    },

    async createExercise() {
      if (!this.newTitle || !this.newScenarioId) {
        this.createError = 'Title and scenario are required.';
        return;
      }
      this.creating = true; this.createError = '';
      const r = await apiFetch('/exercises', {
        method: 'POST',
        body: JSON.stringify({
          title: this.newTitle,
          scenario_id: parseInt(this.newScenarioId, 10),
          llm_enabled: this.newLlmEnabled,
        }),
      });
      this.creating = false;
      if (r && r.ok) {
        this.closeCreate();
        this.newTitle = ''; this.newScenarioId = ''; this.newLlmEnabled = false;
        await this.load();
      } else if (r) {
        const data = await r.json();
        this.createError = data.detail || 'Failed to create exercise.';
      }
    },

    plannedTime(id) {
      const item = this.agenda[id];
      if (!item) return '';
      const when = new Date(item.starts_at);
      try {
        return when.toLocaleString(undefined, {
          timeZone: item.timezone, dateStyle: 'medium', timeStyle: 'short',
        }) + ' · ' + item.timezone;
      } catch {
        return when.toISOString();
      }
    },

    async doTransition(ex, action) {
      this.transitionError = '';
      const r = await apiFetch(`/exercises/${ex.id}/${action}`, { method: 'POST' });
      if (r && r.ok) {
        const updated = await r.json();
        const idx = this.exercises.findIndex(e => e.id === ex.id);
        if (idx !== -1) this.exercises[idx] = updated;
        // The rail caches the live set and never re-inits on soft-nav (#96).
        document.dispatchEvent(new CustomEvent('dt:exercises-changed'));
      } else {
        const data = await readJson(r, {});
        this.transitionError = typeof data?.detail === 'string' ? data.detail : 'Could not change the exercise. Refresh and retry.';
      }
    },

    async deleteExercise(id) {
      if (!confirm('Delete this exercise?')) return;
      await apiFetch(`/exercises/${id}`, { method: 'DELETE' });
      await this.load();
    },
  }));

  Alpine.data('participantView', (exerciseId) => ({
    ...DT.uiHelpers,
    loading: true,
    exercise: null,
    loadError: '',   // non-member/deleted: show a message, not a blank shell (#269)
    role: '',
    injects: [],
    comments: [],
    freeText: {},
    commentDraft: {},
    selectedOption: {},
    submitting: {},
    commentSubmitting: {},
    submitted: {},
    teamResolved: {},
    responseErrors: {},
    commentErrors: {},
    ws: null,
    disconnectWs: null,
    wsTransition: null,
    wsConnected: false,
    wsAccessDenied: false,  // set on a terminal 4003 close (removed/denied) (#264)
    pingInterval: null,
    reconnectTimeout: null,
    destroyed: false,
    _nowMs: 0,              // ticked every 1s so the pause-aware clock re-renders (#116)
    clockInterval: null,

    get isObserver() { return this.role === 'observer'; },
    // Pause-aware exercise clock (#116) — same computation as the facilitator console.
    get elapsedStr() {
      const secs = this.exerciseElapsedSeconds(this.exercise, this._nowMs);
      return secs == null ? '—' : this.fmtClock(secs);
    },
    get currentBriefId() {
      const current = this.injects.find(inj =>
        inj.state === 'released' && !this.submitted[inj.id] && !this.teamResolved[inj.id]
      );
      return current ? current.id : null;
    },

    async init() {
      await this.load();
      if (this.destroyed || !this.exercise) return;
      this._nowMs = Date.now();
      this.clockInterval = setInterval(() => { this._nowMs = Date.now(); }, 1000);
      this.connectWs();
    },

    async load(current = () => !this.destroyed) {
      const submitted = this.submitted;
      const [me, er, ir, rr, cr] = await Promise.all([
        snapshot('/auth/me'),
        snapshot(`/exercises/${exerciseId}`),
        snapshot(`/exercises/${exerciseId}/injects`),
        snapshot(`/exercises/${exerciseId}/responses`),
        snapshot(`/exercises/${exerciseId}/inject-comments`),
      ]);
      if (!current()) return;
      this.loading = false;
      if (!er.data) {
        if (this.exercise) return;
        this.loadError = er.status === 403
          ? 'You are not a member of this exercise. Ask the facilitator to enrol you.'
          : 'This exercise could not be loaded. It may have been deleted.';
        return;
      }
      if (me.data) this.role = me.data.role;
      this.exercise = er.data;
      if (rr.data) {
        // A POST may have succeeded while the GET was pending.
        const fresh = Object.fromEntries(rr.data.map(r => [r.inject_id, true]));
        this.submitted = submitted === this.submitted ? fresh : { ...fresh, ...this.submitted };
      }
      if (cr.data) this.comments = cr.data;
      if (ir.data) {
        this.injects = ir.data
          .filter(i => i.state === 'released' || i.state === 'resolved')
          .map(i => ({ ...i, _options: i.options || [] }));
        this.sortInjects();
      }
      await this.refreshTeamResolutions(current);
    },

    get exId() {
      return this.exercise ? this.padId(this.exercise.id, 3) : '';
    },

    async refreshTeamResolutions(current = () => !this.destroyed) {
      // Only participant progression is scoped to a single enrolment context.
      if (this.role !== 'participant' || this.destroyed) return;
      const r = await apiFetch(`/exercises/${exerciseId}/progression`);
      const progress = await readJson(r);
      if (!current()) return;
      // Completion is final. A late GET cannot undo a newer socket notification.
      for (const row of progress?.resolutions || []) {
        if (row.state === 'resolved') this.teamResolved[row.inject_id] = true;
      }
    },

    async _enrichAndAdd(inj) {
      inj._options = inj.options || [];
      const idx = this.injects.findIndex(i => i.id === inj.id);
      if (idx === -1) this.injects.push(inj);
      else this.injects[idx] = { ...this.injects[idx], ...inj };
      this.sortInjects();
    },

    sortInjects() {
      this.injects.sort((a, b) => {
        const aReleased = a.released_at ? new Date(a.released_at).getTime() : Number.MAX_SAFE_INTEGER;
        const bReleased = b.released_at ? new Date(b.released_at).getTime() : Number.MAX_SAFE_INTEGER;
        if (aReleased !== bReleased) return aReleased - bReleased;
        if ((a.sequence_order || 0) !== (b.sequence_order || 0)) {
          return (a.sequence_order || 0) - (b.sequence_order || 0);
        }
        return (a.id || 0) - (b.id || 0);
      });
    },

    isCurrentBrief(inj) {
      return inj.id === this.currentBriefId;
    },

    commentsFor(injectId) {
      return this.comments
        .filter(comment => comment.inject_id === injectId)
        .sort((a, b) => new Date(a.created_at).getTime() - new Date(b.created_at).getTime());
    },

    briefLabel(inj) {
      if (this.isCurrentBrief(inj)) return 'Current brief';
      if (this.submitted[inj.id] || inj.state === 'resolved' || this.teamResolved[inj.id]) {
        return 'Completed brief';
      }
      return 'Later brief';
    },

    hasOptions(inj) {
      return !!(inj._options && inj._options.length);
    },

    hasValidSelectedOption(inj) {
      const selected = this.selectedOption[inj.id];
      return this.hasOptions(inj) && inj._options.some(opt => opt.id === selected);
    },

    requiresFreeText(inj) {
      return inj.free_text_response !== false || !this.hasOptions(inj);
    },

    responseValidationMessage(inj) {
      if (this.hasOptions(inj) && !this.hasValidSelectedOption(inj)) {
        return 'Select a decision to continue.';
      }
      if (this.requiresFreeText(inj) && !(this.freeText[inj.id] || '').trim()) {
        return this.hasOptions(inj)
          ? 'Explain the reasoning for your decision.'
          : 'Enter a response to continue.';
      }
      return '';
    },

    canSubmit(inj) {
      if (this.exercise.state !== 'active' || this.submitting[inj.id]) return false;
      return !this.responseValidationMessage(inj);
    },

    canComment(inj) {
      if (this.exercise.state !== 'active' || this.commentSubmitting[inj.id]) return false;
      return !!(this.commentDraft[inj.id] || '').trim();
    },

    connectWs() {
      // Cookie-authenticated socket (#68) — shared lifecycle in app.js.
      DT.connectExerciseWs(exerciseId, this, {
        onOpen: current => this.load(current),
        viewParams: true,
        onMessage: async (msg) => {
          if (msg.type === 'inject_released') {
            await this._enrichAndAdd(msg.payload);
          }
          if (msg.type === 'brief_resolved') {
            this.teamResolved[msg.payload.inject_id] = true;
          }
          if (msg.type === 'exercise_state_change') {
            this.exercise = {
              ...this.exercise,
              ...msg.payload,
              state: msg.payload.new_state || msg.payload.state,
            };
            document.dispatchEvent(new CustomEvent('dt:exercises-changed', { detail: msg }));
          }
          if (msg.type === 'inject_comment_created') {
            this.upsertComment(msg.payload);
          }
        },
      });
    },

    destroy() {
      this.destroyed = true;
      if (this.clockInterval) clearInterval(this.clockInterval);
      this.clockInterval = null;
      this.disconnectWs?.();
    },

    async submitResponse(inj) {
      const content = (this.freeText[inj.id] || '').trim();
      const validationMessage = this.responseValidationMessage(inj);
      if (validationMessage) {
        this.responseErrors = { ...this.responseErrors, [inj.id]: validationMessage };
        return;
      }
      this.responseErrors = { ...this.responseErrors, [inj.id]: '' };
      this.submitting = { ...this.submitting, [inj.id]: true };
      const r = await apiFetch(`/exercises/${exerciseId}/responses`, {
        method: 'POST',
        body: JSON.stringify({
          inject_id: inj.id,
          content,
          selected_option: this.selectedOption[inj.id] || null,
        }),
      });
      this.submitting = { ...this.submitting, [inj.id]: false };
      if (r && r.ok) {
        this.submitted = { ...this.submitted, [inj.id]: true };
        return;
      }

      const data = await readJson(r, {});
      const message = data.detail || 'Response could not be submitted.';
      if (r && r.status === 409 && message.toLowerCase().includes('already submitted')) {
        this.submitted = { ...this.submitted, [inj.id]: true };
        return;
      }
      if (r?.status === 409) {
        await this.refreshTeamResolutions();
        if (this.teamResolved[inj.id]) return;
      }
      this.responseErrors = { ...this.responseErrors, [inj.id]: message };
    },

    upsertComment(comment) {
      if (!comment || !comment.id) return;
      const idx = this.comments.findIndex(c => c.id === comment.id);
      if (idx === -1) this.comments = [...this.comments, comment];
      else {
        this.comments[idx] = { ...this.comments[idx], ...comment };
        this.comments = [...this.comments];
      }
    },

    async submitComment(inj) {
      const content = (this.commentDraft[inj.id] || '').trim();
      if (!content) return;
      this.commentErrors = { ...this.commentErrors, [inj.id]: '' };
      this.commentSubmitting = { ...this.commentSubmitting, [inj.id]: true };
      const r = await apiFetch(`/exercises/${exerciseId}/inject-comments`, {
        method: 'POST',
        body: JSON.stringify({ inject_id: inj.id, content }),
      });
      this.commentSubmitting = { ...this.commentSubmitting, [inj.id]: false };
      if (r && r.ok) {
        const comment = await r.json();
        this.upsertComment(comment);
        this.commentDraft = { ...this.commentDraft, [inj.id]: '' };
        return;
      }
      const data = await readJson(r, {});
      this.commentErrors = {
        ...this.commentErrors,
        [inj.id]: data.detail || 'Comment could not be posted.',
      };
    },
  }));

  Alpine.data('facilitatorConsole', (exerciseId) => ({
    transitionError: '',
    ...DT.uiHelpers,
    loading: true,
    exercise: null,
    members: [],
    allUsers: [],
    memberSearch: '',
    injects: [],
    responses: [],
    comments: [],
    assessments: {},
    suggestedInjects: [],
    progression: { cursors: [], resolutions: [] },
    nodeMap: {},
    groupDefs: [],
    newTitle: '',
    newContent: '',
    newGroup: '',
    newAttachment: null,
    newScenarioMinutes: '',
    scenarioSaving: {},
    scenarioErrors: {},
    timeSaveVersion: 0,
    timeSaves: {},
    showAddInject: false,
    showAddMember: false,
    showOpsPanel: false,
    mobilePane: 'injects',
    isMobileConsole: false,
    mobileMediaQuery: null,
    mobileMediaListener: null,
    responseFilter: 'all',
    ws: null,
    disconnectWs: null,
    wsTransition: null,
    wsConnected: false,
    wsAccessDenied: false,  // set on a terminal 4003 close (removed/denied) (#264)
    pingInterval: null,
    reconnectTimeout: null,
    destroyed: false,
    _nowMs: 0,              // ticked every 1s so the pause-aware clock/countdowns re-render (#116)
    clockInterval: null,
    scheduleErrors: {},
    scheduleSaving: {},
    scheduleDraft: {},      // per-inject offset-minutes input model
    scheduleOpen: {},       // per-inject id → is the Schedule reveal expanded

    // Shell getters — the CSP build cannot evaluate `?.` in directives.
    get exState() { return this.exercise ? this.exercise.state : ''; },
    // Pause-aware exercise clock (#116) — ticks client-side from server timestamps.
    get elapsedStr() {
      const secs = this.exerciseElapsedSeconds(this.exercise, this._nowMs);
      return secs == null ? '—' : this.fmtClock(secs);
    },
    get exTitle() { return (this.exercise && this.exercise.title) || '…'; },
    get exId() { return this.exercise ? 'EX-' + this.padId(this.exercise.id, 3) : ''; },
    get commsHref() { return this.exercise ? '/exercises/' + this.exercise.id + '/communications' : '#'; },
    get reviewHref() { return '/exercises/' + (this.exercise ? this.exercise.id : 0) + '/review'; },
    get exportHref() { return '/api/exercises/' + (this.exercise ? this.exercise.id : 0) + '/export'; },
    get exportCsvHref() { return '/api/exercises/' + (this.exercise ? this.exercise.id : 0) + '/export.csv'; },
    get liveCountLabel() {
      const live = this.injects.filter(i => i.state !== 'pending').length;
      return live + '/' + this.injects.length + ' live';
    },
    get mobileInjectCountLabel() {
      const live = this.injects.filter(i => i.state !== 'pending').length;
      return live + '/' + this.injects.length;
    },
    get newAttachmentName() { return this.newAttachment ? this.newAttachment.name : ''; },
    get pendingSuggested() {
      return this.suggestedInjects.filter(s => s.status === 'pending_review');
    },
    get hasPendingSuggestions() { return this.pendingSuggested.length > 0; },
    get pendingSuggestedCount() { return this.pendingSuggested.length; },
    get progressionCursors() { return this.progression.cursors || []; },
    get opsPanelVisible() {
      return this.showOpsPanel || (this.isMobileConsole && this.mobilePane === 'ops');
    },

    get filteredResponses() {
      if (this.responseFilter === 'node')
        return this.responses.filter(r => this.injects.find(i => i.id === r.inject_id)?.state === 'released');
      if (this.responseFilter === 'flagged')
        return this.responses.filter(r => this.assessments[r.id]?.decision_quality === 'poor');
      return this.responses;
    },

    get latestComments() {
      return [...this.comments]
        .sort((a, b) => new Date(b.created_at).getTime() - new Date(a.created_at).getTime())
        .slice(0, 12);
    },

    // "Pull not push" (see CLAUDE.md): responses resolve which injects are valid
    // next steps, but the facilitator still chooses. These are the ones the
    // scenario is pointing at right now — surfaced on the row so the next move
    // is obvious without reading every response card.
    get recommendedInjectIds() {
      const ids = new Set();
      for (const resp of this.responses) {
        // _next_injects, not _next_inject_ids — the latter holds *scenario node*
        // ids ('containment'), which never match an inject row id.
        for (const next of (resp._next_injects || [])) ids.add(next.id);
      }
      return ids;
    },

    isRecommended(inj) {
      return inj.state === 'pending' && this.recommendedInjectIds.has(inj.id);
    },

    toggleSchedule(inj) {
      this.scheduleOpen = { ...this.scheduleOpen, [inj.id]: !this.scheduleOpen[inj.id] };
    },

    get injectSections() {
      const groups = [{ id: null, label: 'Shared', injects: [] }];
      for (const group of this.groupDefs) groups.push({ id: group.id, label: group.label || group.id, injects: [] });
      for (const inj of this.injects) {
        const groupId = inj.group_id || null;
        let section = groups.find(g => g.id === groupId);
        if (!section) {
          section = { id: groupId, label: groupId || 'Shared', injects: [] };
          groups.push(section);
        }
        section.injects.push(inj);
      }
      return groups.filter(g => g.injects.length || g.id === null || this.groupDefs.length);
    },

    get memberSections() {
      const sections = this.groupDefs.map(g => ({ id: g.id, label: g.label || g.id, members: [] }));
      const unassigned = { id: null, label: 'Unassigned', members: [] };
      for (const member of this.members) {
        const section = sections.find(g => g.id === member.group_id) || unassigned;
        section.members.push(member);
      }
      return [...sections, unassigned].filter(s => s.members.length || s.id !== null);
    },

    get filteredUsers() {
      const q = this.memberSearch.toLowerCase();
      const enrolled = new Set(this.members.map(m => m.user_id));
      return this.allUsers.filter(u =>
        !enrolled.has(u.id) &&
        (u.display_name.toLowerCase().includes(q) || u.email.toLowerCase().includes(q))
      );
    },

    userFor(userId) {
      return this.allUsers.find(u => u.id === userId) || null;
    },

    progressionGroupLabel(groupId) {
      if (!groupId) return 'Shared path';
      const group = this.groupDefs.find(item => item.id === groupId);
      return group ? (group.label || group.id) : groupId;
    },

    userDisplayName(userId) {
      return this.userFor(userId)?.display_name || `User #${userId}`;
    },

    userInitials(userId) {
      const name = this.userDisplayName(userId);
      if (name.startsWith('User #')) return 'Us';
      return name.split(' ').map(part => part[0]).join('').slice(0, 2);
    },

    // Initials for an enrolled member (replaces an inline .map arrow in the template).
    memberInitials(userId) {
      const user = this.userFor(userId);
      if (!user) return '#' + userId;
      return user.display_name.split(' ').map(x => x[0]).join('').slice(0, 2);
    },

    memberGroupLabel(userId) {
      return 'Team for ' + this.userDisplayName(userId);
    },

    injectById(injectId) {
      return this.injects.find(i => i.id === injectId) || null;
    },

    responseInjectLabel(resp) {
      const inject = this.injectById(resp.inject_id);
      if (!inject) return `inject #${resp.inject_id}`;
      return inject.title;
    },

    groupLabel(groupId) {
      if (!groupId) return 'Shared';
      const group = this.groupDefs.find(g => g.id === groupId);
      return group?.label || groupId;
    },

    // Inline style for the AI decision-quality pill (replaces an object-literal
    // :style with nested ternaries in the template).
    qualityStyle(quality) {
      const color = quality === 'good' ? '#3b8e5a' : quality === 'adequate' ? '#c08a26' : '#9a3412';
      const shadow = quality === 'good' ? '#3b8e5a33' : quality === 'adequate' ? '#c08a2633' : '#9a341233';
      const bg = quality === 'good' ? '#3b8e5a10' : quality === 'adequate' ? '#c08a2610' : '#9a341210';
      return `color:${color}; box-shadow: inset 0 0 0 1px ${shadow}; background:${bg}`;
    },

    // Sync a <select>'s DOM value after reactive re-render (replaces an inline
    // x-effect arrow, which the CSP build cannot parse).
    syncSelectValue(el, value) {
      this.$nextTick(() => { el.value = value || ''; });
    },

    setMobilePane(pane) {
      if (!['injects', 'responses', 'ops'].includes(pane)) return;
      this.mobilePane = pane;
    },

    focusMobilePane(pane) {
      this.setMobilePane(pane);
      const refs = {
        injects: 'mobileInjectsTab',
        responses: 'mobileResponsesTab',
        ops: 'mobileOpsTab',
      };
      this.$nextTick(() => {
        const tab = this.$refs[refs[pane]];
        if (tab) tab.focus();
      });
    },

    cycleMobilePane(direction) {
      const panes = ['injects', 'responses', 'ops'];
      const current = panes.indexOf(this.mobilePane);
      const next = (current + direction + panes.length) % panes.length;
      this.focusMobilePane(panes[next]);
    },

    initResponsiveConsole() {
      // The desktop rail consumes 240px, so compact the console before its
      // three-pane minimum width would overflow the remaining workspace.
      const query = window.matchMedia('(max-width: 1120px)');
      this.mobileMediaQuery = query;
      this.isMobileConsole = query.matches;
      this.mobileMediaListener = (event) => {
        this.isMobileConsole = event.matches;
      };
      query.addEventListener('change', this.mobileMediaListener);
    },

    isScheduled(inj) {
      return inj.state === 'pending' && inj.release_offset_minutes != null;
    },

    // Seconds until a pending scheduled inject auto-releases (negative once due).
    countdownSeconds(inj) {
      if (inj.release_offset_minutes == null) return null;
      const elapsed = this.exerciseElapsedSeconds(this.exercise, this._nowMs);
      if (elapsed == null) return null;
      return inj.release_offset_minutes * 60 - elapsed;
    },

    countdownLabel(inj) {
      const rem = this.countdownSeconds(inj);
      return rem == null ? '' : this.fmtCountdown(rem);
    },

    // Placeholder for the offset input — shows the current offset when one is set.
    schedulePlaceholder(inj) {
      return inj.release_offset_minutes == null ? 'min' : inj.release_offset_minutes + 'm';
    },

    scheduleFrozen(inj) {
      // A second console may have seen the draft start over WS before reloading
      // its provenance. Only new, exact launches can leave the draft state.
      const provenance = this.exercise?.launch_provenance;
      return inj.created_during_run === false && (provenance === 'exact' ||
        (provenance === 'pending' && ['active', 'paused'].includes(this.exState)));
    },

    canSchedule(inj) {
      return inj.state === 'pending' && this.exState !== 'completed' && !this.scheduleFrozen(inj);
    },

    canEditScenarioTime(inj) {
      return inj.created_during_run === true && inj.state === 'pending' &&
        ['active', 'paused'].includes(this.exState);
    },

    async confirmTime(original, updated, field) {
      const row = this.injectById(original.id);
      if (!row || row.state !== 'pending' || this.destroyed) return;
      // A second facilitator may have edited the same field before this reply
      // arrived. Resolve only a conflicting replacement, using a single-row read.
      if (row !== original && (row[field] ?? null) !== (updated[field] ?? null)) {
        const latest = await snapshot(`/exercises/${exerciseId}/injects/${original.id}`);
        if (this.destroyed || this.injectById(original.id) !== row || row.state !== 'pending') return;
        if (!latest.data) throw new Error('Time confirmation failed');
        updated = latest.data;
      }
      if (updated.state !== 'pending') {
        Object.assign(row, updated);
        return;
      }
      row[field] = updated[field] ?? null;
      // A successful PATCH can precede its socket echo during reconnect.
      this.timeSaves[row.id] = { ...this.timeSaves[row.id], [field]: ++this.timeSaveVersion };
    },

    async saveScenarioTime(inj, raw) {
      if (!this.canEditScenarioTime(inj) || this.scenarioSaving[inj.id]) return;
      const minutes = raw === '' ? null : Number(raw);
      if (minutes !== null && (!Number.isInteger(minutes) || Math.abs(minutes) > 2147483647)) {
        this.scenarioErrors[inj.id] = 'Enter whole minutes between -2147483647 and 2147483647.';
        return;
      }
      this.scenarioSaving[inj.id] = true;
      this.scenarioErrors[inj.id] = '';
      try {
        const r = await apiFetch(`/exercises/${exerciseId}/injects/${inj.id}/scenario-time`, {
          method: 'PATCH',
          body: JSON.stringify({ scenario_time_offset_minutes: minutes }),
        });
        if (!r?.ok) throw new Error('Scenario time update failed');
        await this.confirmTime(inj, await r.json(), 'scenario_time_offset_minutes');
      } catch {
        this.scenarioErrors[inj.id] = 'Could not confirm scenario time. Refresh to check the current value.';
      } finally {
        this.scenarioSaving[inj.id] = false;
      }
    },

    async saveSchedule(inj) {
      const raw = this.scheduleDraft[inj.id];
      const minutes = Number(raw);
      if (raw == null || String(raw).trim() === '' || !Number.isSafeInteger(minutes) || minutes < 0) {
        this.scheduleErrors[inj.id] = 'Enter a whole number of minutes from zero upwards.';
        return;
      }
      await this._patchSchedule(inj, minutes);
    },

    async cancelSchedule(inj) {
      await this._patchSchedule(inj, null);
    },

    async _patchSchedule(inj, minutes) {
      if (!this.canSchedule(inj) || this.scheduleSaving[inj.id]) return;
      this.scheduleSaving[inj.id] = true;
      this.scheduleErrors[inj.id] = '';
      try {
        const r = await apiFetch(`/exercises/${exerciseId}/injects/${inj.id}/schedule`, {
          method: 'PATCH',
          body: JSON.stringify({ release_offset_minutes: minutes }),
        });
        if (!r) throw new Error('No response');
        if (!r.ok) {
          const error = await r.json().catch(() => null);
          const detail = typeof error?.detail === 'string' ? error.detail : 'Refresh and try again.';
          this.scheduleErrors[inj.id] = 'Schedule change failed. ' + detail;
          return;
        }
        await this.confirmTime(inj, await r.json(), 'release_offset_minutes');
        this.scheduleDraft = { ...this.scheduleDraft, [inj.id]: '' };
      } catch {
        this.scheduleErrors[inj.id] = 'Could not confirm the schedule change. Refresh to check the current schedule.';
      } finally {
        this.scheduleSaving[inj.id] = false;
      }
    },

    async init() {
      this.initResponsiveConsole();
      await this.load();
      if (!this.destroyed) this.connectWs();
    },

    async load(current = () => !this.destroyed) {
      const initialIds = new Set(this.injects.map(row => row.id));
      const beforeRead = this.timeSaveVersion;
      const [er, mr, ir, rr, cr, sir, ur, pr] = await Promise.all([
        snapshot(`/exercises/${exerciseId}`),
        snapshot(`/exercises/${exerciseId}/members`),
        snapshot(`/exercises/${exerciseId}/injects`),
        snapshot(`/exercises/${exerciseId}/responses`),
        snapshot(`/exercises/${exerciseId}/inject-comments`),
        snapshot(`/exercises/${exerciseId}/suggested-injects`),
        snapshot('/users'),
        snapshot(`/exercises/${exerciseId}/progression`),
      ]);
      if (!current()) return;
      if (er.data) this.exercise = er.data;
      if (mr.data) this.members = mr.data;
      if (ir.data) {
        const rows = new Map(ir.data.map(row => [row.id, row]));
        for (const row of this.injects) {
          const fresh = rows.get(row.id);
          if (!fresh) {
            // Creation sends no socket frame. Preserve only additions made during this read.
            if (!initialIds.has(row.id)) rows.set(row.id, row);
          } else if (fresh.state === 'pending' && row.state === 'pending' && this.timeSaves[row.id]) {
            // Keep unrelated changes from the server, including the other time field.
            for (const [field, version] of Object.entries(this.timeSaves[row.id])) {
              if (version > beforeRead) fresh[field] = row[field];
            }
          }
        }
        this.injects = [...rows.values()];
      }
      if (rr.data) {
        this.responses = rr.data.map(r => ({
          ...r,
          _next_inject_ids: r.next_inject_ids || [],
          _next_injects: r.next_injects || [],
        }));
      }
      if (cr.data) this.comments = cr.data;
      if (sir.data) this.suggestedInjects = sir.data;
      if (ur.data) this.allUsers = ur.data;
      if (pr.data) this.progression = pr.data;
      if (this.exercise?.scenario_id) {
        const { data: sc } = await snapshot(`/scenarios/${this.exercise.scenario_id}`);
        if (!current()) return;
        if (sc) {
          this.nodeMap = Object.fromEntries((sc.definition?.injects || []).map(n => [n.id, n]));
          this.groupDefs = sc.definition?.participant_teams || [];
        }
      }
      this.loading = false;
      if (!this.clockInterval) this._startClock();
    },

    // One 1s tick drives both the pause-aware exercise clock and every scheduled-inject
    // countdown via `_nowMs` (a reactive dep of the getters). No per-second WS traffic.
    _startClock() {
      if (this.destroyed) return;
      if (this.clockInterval) clearInterval(this.clockInterval);
      this._nowMs = Date.now();
      this.clockInterval = setInterval(() => { this._nowMs = Date.now(); }, 1000);
    },

    connectWs() {
      // Cookie-authenticated socket (#68) — shared lifecycle in app.js. The
      // console is always the real facilitator view, so no view-preview params.
      DT.connectExerciseWs(exerciseId, this, {
        onOpen: async current => {
          await this.load(current);
          // The list carries only assessment IDs. Fetch missing details serially
          // so reconnecting to a busy exercise doesn't fan out a burst of GETs.
          for (const row of this.responses) {
            if (!current()) return;
            if (!row.assessment_id || this.assessments[row.id]?.id === row.assessment_id) continue;
            const { data } = await snapshot(`/exercises/${exerciseId}/responses/${row.id}/assessment`);
            if (current() && data) this.assessments[row.id] = data;
          }
        },
        onMessage: (msg) => {
          if (msg.type === 'inject_released') {
            const idx = this.injects.findIndex(i => i.id === msg.payload.id);
            if (idx !== -1) this.injects[idx] = msg.payload;
            else this.injects.push(msg.payload);
          }
          if (msg.type === 'response_submitted') {
            const r = {
              ...msg.payload.response,
              _next_inject_ids: msg.payload.next_inject_ids || [],
              _next_injects: msg.payload.next_injects || [],
            };
            if (!this.responses.some(row => row.id === r.id)) this.responses.unshift(r);
            const inject = this.injectById(r.inject_id);
            if (inject && msg.payload.inject_state === 'resolved') inject.state = 'resolved';
            if (msg.payload.progression) this.progression = msg.payload.progression;
          }
          if (msg.type === 'inject_updated') {
            const idx = this.injects.findIndex(i => i.id === msg.payload.id);
            // These are full facilitator frames. A cleared label is omitted on the wire.
            if (idx !== -1) this.injects[idx] = {
              ...this.injects[idx],
              ...msg.payload,
              scenario_time_offset_minutes: msg.payload.scenario_time_offset_minutes ?? null,
            };
          }
          if (msg.type === 'inject_comment_created') {
            this.upsertComment(msg.payload);
          }
          if (msg.type === 'exercise_state_change') {
            this.exercise = {
              ...this.exercise,
              ...msg.payload,
              state: msg.payload.new_state || msg.payload.state,
            };
            this._startClock();
            document.dispatchEvent(new CustomEvent('dt:exercises-changed', { detail: msg }));
          }
          if (msg.type === 'assessment_ready') {
            this.assessments[msg.payload.response_id] = msg.payload.assessment;
            this.assessments = { ...this.assessments };
          }
          if (msg.type === 'inject_suggested') {
            if (!this.suggestedInjects.some(row => row.id === msg.payload.id)) {
              this.suggestedInjects.unshift(msg.payload);
            }
          }
        },
      });
    },

    destroy() {
      this.destroyed = true;
      if (this.mobileMediaQuery && this.mobileMediaListener) {
        this.mobileMediaQuery.removeEventListener('change', this.mobileMediaListener);
      }
      this.mobileMediaQuery = null;
      this.mobileMediaListener = null;
      if (this.clockInterval) clearInterval(this.clockInterval);
      this.clockInterval = null;
      this.disconnectWs?.();
    },

    async transition(action) {
      this.transitionError = '';
      const r = await apiFetch(`/exercises/${exerciseId}/${action}`, { method: 'POST' });
      if (r && r.ok) {
        this.exercise = await r.json();
        this._startClock();
        // The rail caches the live set and never re-inits on soft-nav (#96).
        document.dispatchEvent(new CustomEvent('dt:exercises-changed'));
      } else {
        const data = await readJson(r, {});
        this.transitionError = typeof data?.detail === 'string' ? data.detail : 'Could not change the exercise. Refresh and retry.';
      }
    },

    async releaseInject(inj) {
      const r = await apiFetch(`/exercises/${exerciseId}/injects/${inj.id}/release`, { method: 'POST' });
      if (r && r.ok) {
        const updated = await r.json();
        const idx = this.injects.findIndex(i => i.id === inj.id);
        if (idx !== -1) this.injects[idx] = updated;
      }
    },

    async releaseInjectById(injectId) {
      const inj = this.injectById(injectId);
      if (inj) await this.releaseInject(inj);
    },

    upsertCreatedInject(row) {
      // A reconnect or release frame may already have supplied newer state.
      const idx = this.injects.findIndex(i => i.id === row.id);
      if (idx === -1) this.injects.push(row);
      else this.injects[idx] = { ...row, ...this.injects[idx] };
    },

    async addInject() {
      if (!this.newTitle || !this.newContent) return;
      const payload = new FormData();
      payload.append('title', this.newTitle);
      payload.append('content', this.newContent);
      payload.append('group_id', this.newGroup || '');
      payload.append('sequence_order', String(this.injects.length));
      if (this.newScenarioMinutes !== '') {
        payload.append('scenario_time_offset_minutes', String(Number(this.newScenarioMinutes)));
      }
      if (this.newAttachment) payload.append('attachment', this.newAttachment);
      const r = await apiFetch(`/exercises/${exerciseId}/injects`, {
        method: 'POST',
        body: payload,
      });
      if (r && r.ok) {
        this.upsertCreatedInject(await r.json());
        this.newScenarioMinutes = '';
        this.newTitle = ''; this.newContent = ''; this.newGroup = ''; this.newAttachment = null;
        if (this.$refs.injectAttachment) this.$refs.injectAttachment.value = '';
      }
    },

    async addMember(userId) {
      const r = await apiFetch(`/exercises/${exerciseId}/members`, {
        method: 'POST',
        body: JSON.stringify({ user_id: userId }),
      });
      if (r && r.ok) {
        this.memberSearch = '';
        const mr = await apiFetch(`/exercises/${exerciseId}/members`);
        if (mr && mr.ok) this.members = await mr.json();
      }
    },

    async removeMember(userId) {
      if (!confirm('Remove this member?')) return;
      await apiFetch(`/exercises/${exerciseId}/members/${userId}`, { method: 'DELETE' });
      const mr = await apiFetch(`/exercises/${exerciseId}/members`);
      if (mr && mr.ok) this.members = await mr.json();
    },

    // Single-call wrapper for the group <select> @change — the strict-CSP Alpine
    // parser (#77) can't evaluate a compound "a = b; f()" directive expression.
    changeMemberGroup(member, value) {
      member.group_id = value || null;
      this.setMemberGroup(member, member.group_id);
    },

    async setMemberGroup(member, groupId) {
      const r = await apiFetch(`/exercises/${exerciseId}/members/${member.user_id}`, {
        method: 'PATCH',
        body: JSON.stringify({ group_id: groupId || null }),
      });
      if (r && r.ok) {
        const updated = await r.json();
        const idx = this.members.findIndex(m => m.user_id === member.user_id);
        if (idx !== -1) this.members[idx] = updated;
      }
    },

    // Clear the pending inject attachment (single-call for the CSP parser, #77).
    clearInjectAttachment() {
      this.newAttachment = null;
      if (this.$refs.injectAttachment) this.$refs.injectAttachment.value = '';
    },

    async approveSuggestion(s) {
      const r = await apiFetch(`/exercises/${exerciseId}/suggested-injects/${s.id}/approve`, { method: 'POST' });
      if (r && r.ok) {
        this.upsertCreatedInject(await r.json());
        const idx = this.suggestedInjects.findIndex(x => x.id === s.id);
        if (idx !== -1) this.suggestedInjects[idx] = { ...s, status: 'approved' };
      }
    },

    async rejectSuggestion(s) {
      const r = await apiFetch(`/exercises/${exerciseId}/suggested-injects/${s.id}/reject`, { method: 'POST' });
      if (r && r.ok) {
        const idx = this.suggestedInjects.findIndex(x => x.id === s.id);
        if (idx !== -1) this.suggestedInjects[idx] = { ...s, status: 'rejected' };
      }
    },

    upsertComment(comment) {
      if (!comment || !comment.id) return;
      const idx = this.comments.findIndex(c => c.id === comment.id);
      if (idx === -1) this.comments.unshift(comment);
      else {
        this.comments[idx] = { ...this.comments[idx], ...comment };
        this.comments = [...this.comments];
      }
    },
  }));
});
