// Draft preparation is separate from the live exercise console.
document.addEventListener('alpine:init', () => {
  Alpine.data('exercisePreparation', (exerciseId) => {
    const exercise = '/exercises/' + exerciseId;
    const base = exercise + '/preparation';

    async function request(path, method = 'GET', body) {
      const response = await apiFetch(path, { method, body: JSON.stringify(body) });
      if (!response) throw new Error('Connection lost. Refresh to check the saved state.');
      const data = await response.json().catch(() => null);
      if (!response.ok) {
        const detail = data?.detail;
        const message = Array.isArray(detail) ? detail.map(d => d.msg).join(' ') : detail;
        throw new Error(typeof message === 'string' ? message : 'Could not complete this action. Refresh and try again.');
      }
      if (!data) throw new Error('Missing response. Refresh to check the saved state.');
      return data;
    }

    return {
      ...DT.uiHelpers,
      title: 'Prepare exercise',
      ready: false,
      busy: false,
      error: '',
      status: '',
      plan: {},
      required: [],
      dirty: false,
      edits: 0,
      stale: false,
      checks: [],
      notices: [],
      members: [],
      sources: [],
      teams: [],
      source: '',
      candidates: [],
      previewed: false,

      init() { this.refresh(); },

      get pending() { return this.dirty || this.selected.length > 0; },
      ifPending(event) {
        if (this.pending) event.preventDefault();
      },
      personLabel(person) {
        const id = 'User #' + person.user_id;
        return person.name && !person.name.includes('@') ? person.name + ' · ' + id : id;
      },
      resetTeamIfUnchecked(person, input) {
        if (!input.checked) person.team = '';
      },

      get blocked() { return this.stale || this.checks.some(c => c.required && !c.passed); },
      get selected() { return this.candidates.filter(c => c.selected); },
      get summary() {
        if (this.stale) return 'Refresh checks before starting';
        if (this.blocked) return 'Required checks failed';
        const warnings = this.checks.filter(c => !c.passed).length;
        return warnings ? warnings + (warnings === 1 ? ' warning' : ' warnings') : 'Checks passed';
      },

      async run(message, action) {
        if (this.busy) return;
        this.busy = true;
        this.error = '';
        this.status = message;
        try {
          await action();
        } catch (error) {
          this.status = '';
          this.error = error.message || 'Could not complete this action. Please try again.';
          this.$nextTick(() => this.$refs.error?.focus());
        } finally {
          this.busy = false;
        }
      },

      async load(discardAt = -1) {
        const data = await request(base).catch(error => {
          this.stale = true;
          throw error;
        });
        this.title = data.title;
        this.checks = data.checks;
        this.members = data.members;
        this.sources = data.sources;
        this.teams = data.teams;
        this.notices = data.notices;
        // Only discard the edits that were present when the user confirmed Refresh.
        if (!this.dirty || this.edits === discardAt) {
          this.dirty = false;
          this.plan = {
            ...data.plan,
            local_start: data.plan.local_start || '',
            fold: String(data.plan.fold ?? ''),
            reminder_minutes: String(data.plan.reminder_minutes ?? ''),
          };
          this.required = [...data.plan.required_checks];
        }
        this.ready = true;
        this.stale = false;
      },

      refresh() {
        if (this.pending && !confirm('Discard unsaved changes and reload the draft?')) return;
        this.run('Loading preparation…', async () => {
          const refreshing = this.ready;
          await this.load(this.edits);
          this.clearPreview();
          this.status = refreshing ? 'Preparation refreshed.' : '';
        });
      },

      planChanged() {
        this.edits++;
        this.dirty = true;
        if (!this.busy) this.status = '';
      },

      timingChanged() {
        this.planChanged();
        this.plan.fold = '';
        if (!this.plan.local_start) this.plan.reminder_minutes = '';
      },

      save() {
        if (!this.dirty) return;
        this.run('Saving plan…', async () => {
          const edits = this.edits;
          const p = this.plan;
          const saved = await request(base + '/plan', 'PUT', {
            revision: p.revision,
            local_start: p.local_start || null,
            timezone: p.timezone.trim(),
            fold: p.local_start && p.fold !== '' ? Number(p.fold) : null,
            duration_minutes: Number(p.duration_minutes),
            reminder_minutes: p.local_start && p.reminder_minutes ? Number(p.reminder_minutes) : null,
            required_checks: this.required,
          });
          // Keep the acknowledged revision even when the follow-up GET fails.
          this.plan.revision = saved.revision;
          this.dirty = this.edits !== edits;
          await this.reloadAfter('Plan saved.');
          if (this.dirty) this.status = 'Earlier changes saved. Save your latest edits before starting.';
        });
      },

      async reloadAfter(message) {
        try {
          await this.load();
        } catch (error) {
          throw new Error(message + ' Could not reload preparation. ' + error.message);
        }
        this.status = message;
      },

      clearPreview() {
        this.source = '';
        this.previewed = false;
        this.candidates = [];
      },

      preview(select) {
        const source = select.value;
        if (this.selected.length && !confirm('Discard the current roster selection?')) {
          select.value = this.source;
          return;
        }
        select.value = this.source;
        if (!source) {
          this.clearPreview();
          this.status = '';
          this.error = '';
          return;
        }
        this.run('Loading roster…', async () => {
          const rows = await request(base + '/roster/' + source);
          this.source = source;
          this.candidates = rows.map(row => ({ ...row, selected: false, team: '' }));
          this.previewed = true;
          this.status = 'Showing roster from EX-' + source + '.';
        });
      },

      addSelected() {
        if (!this.selected.length || this.selected.length > 50) return;
        this.run('Adding selected members…', async () => {
          const members = this.selected.map(c => ({
            user_id: c.user_id, role: c.role, group_id: c.team || null,
          }));
          const result = await request(base + '/roster/' + this.source, 'POST', { members });
          this.clearPreview();
          const count = result.added;
          await this.reloadAfter(count ? 'Added ' + count + (count === 1 ? ' member.' : ' members.')
            : 'Everyone selected was already enrolled.');
        });
      },

      invite(member, select) {
        const next = select.value;
        select.value = member.invitation_state;
        this.run('Updating invitation…', async () => {
          await request(base + '/members/' + member.user_id + '/invitation', 'PUT', {
            member_id: member.member_id, expected_state: member.invitation_state, invitation_state: next,
          });
          await this.reloadAfter('Invitation updated.');
        });
      },

      rehearse() {
        if (this.dirty) return;
        this.run('Testing private delivery…', async () => {
          const notice = await request(base + '/rehearse', 'POST');
          const delivered = notice.outcome === 'delivered';
          await this.reloadAfter(delivered ? 'Delivery test passed.' : 'Private delivery unavailable.');
          if (!delivered) throw new Error('Private delivery unavailable. Review the delivery check.');
        });
      },

      launch() {
        if (!this.ready || this.blocked || this.pending) return;
        this.run('Starting exercise…', async () => {
          await request(exercise + '/start', 'POST');
          document.dispatchEvent(new CustomEvent('dt:exercises-changed'));
          window.location.assign(exercise + '/facilitate');
        });
      },
    };
  });
});
