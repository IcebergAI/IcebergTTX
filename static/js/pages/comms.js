// Communications inbox component — registered via Alpine.data (strict CSP, #77).

document.addEventListener('alpine:init', () => {
  Alpine.data('commsInbox', (exerciseId) => ({
    ...DT.uiHelpers,
    ...DT.dialogHelpers,
    comms: [],
    commSearch: '',
    directionFilter: 'all',
    selected: null,
    mobilePane: 'list',
    isF: false,
    showCompose: false,
    showSend: false,
    ws: null,
    disconnectWs: null,
    wsTransition: null,
    wsConnected: false,
    wsAccessDenied: false,  // set on a terminal 4003 close (removed/denied) (#264)
    pingInterval: null,
    reconnectTimeout: null,
    destroyed: false,
    teamOptions: [],
    compose: { external_entity: '', subject: '', body: '', visible_to_teams: [] },
    send: {
      recipient_type: 'external',
      recipient_team: '',
      external_entity: '',
      subject: '',
      body: '',
    },

    get filteredComms() {
      const q = this.commSearch.toLowerCase();
      return this.comms.filter(c => {
        const matchesDirection =
          this.directionFilter === 'all' || c.direction === this.directionFilter;
        const matchesSearch =
          !q || c.subject.toLowerCase().includes(q) || c.body.toLowerCase().includes(q);
        return matchesDirection && matchesSearch;
      });
    },

    get selectedId() {
      return this.selected ? this.padId(this.selected.id, 3) : '';
    },

    get commCountLabel() {
      const n = this.filteredComms.length;
      return n === 1 ? '1 message' : n + ' messages';
    },

    async init() {
      const me = await apiFetch('/auth/me');
      if (me && me.ok) {
        const d = await me.json();
        if (this.destroyed) return;
        this.isF = d.role === 'facilitator';
      }
      if (this.destroyed) return;
      await this.loadTeamOptions();
      if (this.destroyed) return;
      await this.load();
      if (!this.destroyed) this.connectWs();
    },

    async loadTeamOptions() {
      const teams = await apiFetch(`/exercises/${exerciseId}/teams`);
      if (!teams || !teams.ok) return;
      const options = await teams.json();
      if (!this.destroyed) this.teamOptions = options;
    },

    async load(current = () => !this.destroyed) {
      const alreadyRead = new Set(this.comms.filter(c => c.is_read).map(c => c.id));
      const r = await apiFetch(`/exercises/${exerciseId}/communications`);
      if (!r?.ok) return;
      const comms = await r.json();
      if (!current()) return;
      // A read can commit while the list is in flight. Keep only those new
      // receipts, never a row or other fields missing from the server snapshot.
      const receipts = new Map();
      for (const c of this.comms) {
        if (c.is_read && c.read_at && !alreadyRead.has(c.id)) receipts.set(c.id, c.read_at);
      }
      for (const c of comms) {
        if (!c.is_read && receipts.has(c.id)) {
          c.is_read = true;
          c.read_at = receipts.get(c.id);
        }
      }
      this.comms = comms;
      if (this.selected) this.selected = comms.find(c => c.id === this.selected.id) || null;
    },

    async open(c) {
      const r = await apiFetch(`/exercises/${exerciseId}/communications/${c.id}`);
      if (r && r.ok) {
        let updated = await r.json();
        if (!updated.is_read) {
          const marked = await apiFetch(
            `/exercises/${exerciseId}/communications/${c.id}/read`,
            { method: 'PUT' },
          );
          if (marked && marked.ok) {
            updated = await marked.json();
            // One fewer unread — tell the rail badge.
            document.dispatchEvent(new CustomEvent('dt:comms-changed'));
          }
        }
        this.upsertComm(updated, { preserveOrder: true });
        this.selected = updated;
        this.mobilePane = 'reader';
        this.$nextTick(() => {
          const back = this.$root.querySelector('.comm-mobile-back');
          if (window.matchMedia('(max-width: 760px)').matches && back) back.focus();
        });
      }
    },

    showList() {
      const selectedId = this.selected && this.selected.id;
      this.mobilePane = 'list';
      this.$nextTick(() => {
        if (selectedId === null || selectedId === undefined) return;
        const row = this.$root.querySelector(`[data-comm-id="${selectedId}"]`);
        if (row) row.focus();
      });
    },

    upsertComm(comm, { preserveOrder = false } = {}) {
      const idx = this.comms.findIndex(x => x.id === comm.id);
      if (idx !== -1) {
        this.comms[idx] = comm;
        return;
      }
      if (preserveOrder) this.comms.push(comm);
      else this.comms.unshift(comm);
    },

    openSendReply(comm) {
      this.send.recipient_type = 'external';
      this.send.recipient_team = '';
      this.send.external_entity = comm.external_entity || '';
      this.send.subject = this.replySubject(comm.subject);
      this.send.body = '';
      this.showSend = true;
      this.focusDialog('sendRecipient');
    },

    openSend() {
      this.showSend = true;
      this.focusDialog('sendRecipient');
    },

    openInjectInbound(comm = null) {
      const source = comm || null;
      if (!source) {
        this.compose = { external_entity: '', subject: '', body: '', visible_to_teams: [] };
        this.showCompose = true;
        this.focusDialog('composeFrom');
        return;
      }
      this.compose.external_entity = source.external_entity || '';
      this.compose.subject = this.replySubject(source.subject);
      this.compose.body = '';
      this.compose.visible_to_teams = this.replyTargetTeams(source);
      this.showCompose = true;
      this.focusDialog('composeFrom');
    },

    closeCompose() {
      this.showCompose = false;
      this.restoreDialogFocus();
    },

    closeSend() {
      this.showSend = false;
      this.restoreDialogFocus();
    },

    replySubject(subject) {
      const trimmed = (subject || '').trim();
      if (!trimmed) return '';
      return /^re:\s*/i.test(trimmed) ? trimmed : `Re: ${trimmed}`;
    },

    replyTargetTeams(comm) {
      if (comm.direction === 'outbound' && comm.sender_team) return [comm.sender_team];
      return comm.visible_to_teams ? [...comm.visible_to_teams] : [];
    },

    async sendComm() {
      if (this.send.recipient_type === 'team' && !this.send.recipient_team) return;
      const teams = this.send.recipient_type === 'team' ? [this.send.recipient_team] : null;
      const r = await apiFetch(`/exercises/${exerciseId}/communications`, {
        method: 'POST',
        body: JSON.stringify({
          direction: 'outbound',
          external_entity: teams ? null : this.send.external_entity,
          subject: this.send.subject,
          body: this.send.body,
          visible_to_teams: teams,
        }),
      });
      if (r && r.ok) {
        const created = await r.json();
        this.upsertComm(created);
        this.showSend = false;
        this.restoreDialogFocus();
        this.send = {
          recipient_type: 'external',
          recipient_team: '',
          external_entity: '',
          subject: '',
          body: '',
        };
      }
    },

    async injectComm() {
      const teams = this.compose.visible_to_teams.length ? this.compose.visible_to_teams : null;
      const r = await apiFetch(`/exercises/${exerciseId}/communications/inject`, {
        method: 'POST',
        body: JSON.stringify({
          external_entity: this.compose.external_entity,
          subject: this.compose.subject,
          body: this.compose.body,
          visible_to_teams: teams,
        }),
      });
      if (r && r.ok) {
        const created = await r.json();
        this.upsertComm(created);
        this.showCompose = false;
        this.restoreDialogFocus();
        this.compose = { external_entity: '', subject: '', body: '', visible_to_teams: [] };
      }
    },

    connectWs() {
      // Cookie-authenticated socket (#68) — shared lifecycle in app.js.
      DT.connectExerciseWs(exerciseId, this, {
        viewParams: true,
        onOpen: current => this.load(current),
        onMessage: (msg) => {
          if (msg.type === 'communication_received') {
            this.upsertComm(msg.payload);
            document.dispatchEvent(new CustomEvent('dt:comms-changed'));
          }
        },
      });
    },

    destroy() {
      this.destroyed = true;
      this.disconnectWs?.();
    },

    commListMeta(comm) {
      if (comm.direction === 'inbound') {
        return `In · ${comm.external_entity || 'Internal'}`;
      }
      const entity = this.commRecipientLabel(comm);
      return comm.sender_team
        ? `Out · ${this.teamDisplay(comm.sender_team)} · ${entity}`
        : `Out · ${entity}`;
    },
    commBadgeLabel(comm) {
      if (comm.direction === 'inbound') {
        return `Inbound · ${comm.external_entity || 'Internal'}`;
      }
      const entity = this.commRecipientLabel(comm);
      return comm.sender_team
        ? `Outbound · ${this.teamDisplay(comm.sender_team)} · ${entity}`
        : `Outbound · ${entity}`;
    },
    hasTeamRecipients(comm) {
      return !!(comm.visible_to_teams && comm.visible_to_teams.length);
    },
    commRecipientLabel(comm) {
      if (this.hasTeamRecipients(comm)) {
        return comm.visible_to_teams.map(t => this.teamDisplay(t)).join(', ');
      }
      return comm.external_entity || 'Internal';
    },
    teamDisplay(id) {
      const team = this.teamOptions.find(t => t.id === id);
      return team?.label || id;
    },
    teamLabel(team) { return team?.label || team?.id || ''; },
  }));
});
