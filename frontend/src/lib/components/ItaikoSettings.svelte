<script lang="ts">
  import LoaderCircleIcon from "@lucide/svelte/icons/loader-circle";
  import RefreshCwIcon from "@lucide/svelte/icons/refresh-cw";
  import SaveIcon from "@lucide/svelte/icons/save";
  import { readItaikoSettings, saveItaikoSettings } from "$lib/api.js";
  import { Badge } from "$lib/components/ui/badge/index.js";
  import { Button } from "$lib/components/ui/button/index.js";
  import { Input } from "$lib/components/ui/input/index.js";
  import { Label } from "$lib/components/ui/label/index.js";
  import { Switch } from "$lib/components/ui/switch/index.js";
  import type { Cabinet, ItaikoDevice } from "$lib/types.js";

  let { token, cabinet }: { token: string; cabinet: Cabinet } = $props();

  const pads = [
    { name: "Don left", light: 0, heavy: 10, cutoff: 14 },
    { name: "Ka left", light: 1, heavy: 11, cutoff: 15 },
    { name: "Don right", light: 2, heavy: 12, cutoff: 16 },
    { name: "Ka right", light: 3, heavy: 13, cutoff: 17 },
  ];
  const timings = [
    { key: 4, name: "Don debounce", help: "Minimum delay between center hits", max: 1000 },
    { key: 5, name: "Ka debounce", help: "Minimum delay between rim hits", max: 1000 },
    { key: 6, name: "Crosstalk suppression", help: "Reject nearby opposite-pad hits", max: 1000 },
    { key: 7, name: "Key hold", help: "Keyboard press duration", max: 1000 },
    { key: 8, name: "Per-sensor debounce", help: "Minimum delay on the same sensor", max: 1000 },
    { key: 46, name: "Roll boost", help: "Extra hold time during drum rolls", max: 50 },
  ];

  /* Two drums are indistinguishable over USB, so the cabinet reports the
     firmware's USB mode and that is what names the sides: the left drum runs
     as keyboard P1, the right as P2. USB attach order is not a side. */
  function sideLabel(device: ItaikoDevice) {
    if (device.mode === "KEYBOARD_P1") return "Left drum";
    if (device.mode === "KEYBOARD_P2") return "Right drum";
    return `Drum ${device.index + 1}`;
  }

  function sideOrder(device: ItaikoDevice) {
    if (device.mode === "KEYBOARD_P1") return 0;
    if (device.mode === "KEYBOARD_P2") return 1;
    return 2 + device.index;
  }

  let selected = $state<number | null>(null);
  let drafts = $state<Record<number, Record<string, number>>>({});
  let baselines = $state<Record<number, Record<string, number>>>({});
  let snapshots = $state<Record<number, string>>({});
  let loading = $state<Record<number, boolean>>({});
  let saving = $state<Record<number, boolean>>({});
  let errors = $state<Record<number, string>>({});
  let automaticallyRead = new Set<number>();

  /* Each drum is configured on its own, so the panel edits exactly one at a
     time and re-seeds its draft whenever the selection or the cabinet's
     reported values change. */
  const devices = $derived([...cabinet.itaiko].sort((a, b) => sideOrder(a) - sideOrder(b)));
  const device = $derived(
    selected === null
      ? devices[0]
      : (devices.find((entry) => entry.index === selected) ?? devices[0]),
  );

  const draft = $derived(device ? (drafts[device.index] ?? {}) : {});
  const baseline = $derived(device ? (baselines[device.index] ?? {}) : {});
  const dirtySettings = $derived(
    Object.fromEntries(
      Object.entries(draft).filter(([key, value]) => baseline[key] !== value),
    ),
  );
  const dirty = $derived(Object.keys(dirtySettings).length > 0);

  /* Read every attached drum once as soon as this panel opens. Both requests
     are started together and remain independent all the way to their USB
     endpoints. Going offline resets the guard so a reconnect gets a fresh
     pair of snapshots. */
  $effect(() => {
    if (!cabinet.control_online) {
      automaticallyRead = new Set<number>();
      return;
    }
    const attached = new Set(devices.map((entry) => entry.index));
    for (const index of automaticallyRead) {
      if (!attached.has(index)) automaticallyRead.delete(index);
    }
    const unread = devices.filter((entry) => !automaticallyRead.has(entry.index));
    if (!unread.length) return;
    for (const entry of unread) automaticallyRead.add(entry.index);
    void Promise.all(unread.map((entry) => refreshDevice(entry.index)));
  });

  /* Adopt complete controller snapshots, but never overwrite unsaved edits.
     Each drum owns a separate draft and baseline. */
  $effect(() => {
    for (const entry of devices) {
      if (!Object.keys(entry.settings).length) continue;
      const snapshot = JSON.stringify(entry.settings);
      if (snapshots[entry.index] === snapshot) continue;
      const previousDraft = drafts[entry.index] ?? {};
      const previousBaseline = baselines[entry.index] ?? {};
      const hasEdits = Object.entries(previousDraft).some(
        ([key, value]) => previousBaseline[key] !== value,
      );
      baselines = { ...baselines, [entry.index]: { ...entry.settings } };
      snapshots = { ...snapshots, [entry.index]: snapshot };
      if (!hasEdits)
        drafts = { ...drafts, [entry.index]: { ...entry.settings } };
    }
  });

  function setValue(key: number, value: number, maximum: number) {
    if (!Number.isFinite(value)) return;
    if (!device) return;
    drafts = {
      ...drafts,
      [device.index]: {
        ...draft,
        [String(key)]: Math.max(0, Math.min(maximum, Math.round(value))),
      },
    };
  }

  function inputValue(key: number, maximum: number, event: Event) {
    setValue(key, (event.currentTarget as HTMLInputElement).valueAsNumber, maximum);
  }

  function adopt(index: number, remote: ItaikoDevice) {
    const settings = { ...remote.settings };
    baselines = { ...baselines, [index]: settings };
    drafts = { ...drafts, [index]: { ...settings } };
    snapshots = { ...snapshots, [index]: JSON.stringify(settings) };
  }

  async function refreshDevice(index: number) {
    loading = { ...loading, [index]: true };
    errors = { ...errors, [index]: "" };
    try {
      const result = await readItaikoSettings(token, cabinet.cabinet_id, index);
      adopt(index, result.device);
    } catch (reason) {
      errors = {
        ...errors,
        [index]: reason instanceof Error ? reason.message : "Could not read ITAIKO settings",
      };
    } finally {
      loading = { ...loading, [index]: false };
    }
  }

  async function refreshAll() {
    await Promise.all(devices.map((entry) => refreshDevice(entry.index)));
  }

  async function save() {
    if (!device || !dirty) return;
    const index = device.index;
    saving = { ...saving, [index]: true };
    errors = { ...errors, [index]: "" };
    try {
      const result = await saveItaikoSettings(
        token,
        cabinet.cabinet_id,
        index,
        dirtySettings,
      );
      adopt(index, result.device);
    } catch (reason) {
      errors = {
        ...errors,
        [index]: reason instanceof Error ? reason.message : "Could not save ITAIKO settings",
      };
    } finally {
      saving = { ...saving, [index]: false };
    }
  }

  const usable = $derived(cabinet.control_online && Object.keys(draft).length > 0);
  const busy = $derived(
    !!device &&
      (device.settings_state === "reading" ||
        device.settings_state === "saving" ||
        !!loading[device.index] ||
        !!saving[device.index]),
  );
  const error = $derived(device ? (errors[device.index] ?? "") : "");
</script>

<div class="grid gap-5">
  <div class="flex flex-col gap-3 sm:flex-row sm:items-start sm:justify-between">
    <div>
      <div class="flex flex-wrap items-center gap-2">
        <h3 class="text-sm font-semibold">{device ? sideLabel(device) : "ITAIKO drum"} settings</h3>
        <Badge
          variant={device?.input_state === "ready" ? "default" : "outline"}
          class={device?.input_state === "ready" ? "bg-emerald-600 hover:bg-emerald-600" : ""}
        >
          {device?.input_state === "ready" ? "Connected" : (device?.input_state ?? "disconnected")}
        </Badge>
        {#if device?.edition}<Badge variant="outline">{device.edition} {device.version}</Badge>{/if}
      </div>
      {#if devices.length > 1}
        <div class="mt-2 flex gap-1">
          {#each devices as entry (entry.index)}
            <Button
              variant={entry.index === device?.index ? "default" : "outline"}
              size="sm"
              onclick={() => (selected = entry.index)}
            >
              {sideLabel(entry)}
            </Button>
          {/each}
        </div>
      {/if}
      <p class="mt-1 text-xs text-muted-foreground">
        Reads and saves use the controller's settings channel without pausing drum input. Only changed values are written.
      </p>
    </div>
    <div class="flex gap-2">
      <Button variant="outline" size="sm" disabled={!cabinet.control_online} onclick={refreshAll}>
        <RefreshCwIcon class={Object.values(loading).some(Boolean) ? "animate-spin" : ""} /> Refresh both
      </Button>
      <Button size="sm" disabled={!usable || !dirty || busy} onclick={save}>
        {#if device && saving[device.index]}<LoaderCircleIcon class="animate-spin" />{:else}<SaveIcon />{/if}
        Save to drum
      </Button>
    </div>
  </div>

  {#if error || device?.error}
    <p class="rounded-md border border-destructive/30 bg-destructive/10 px-3 py-2 text-sm text-destructive">
      {error || device?.error}
    </p>
  {/if}

  {#if !Object.keys(draft).length}
    <div class="rounded-lg border border-dashed py-12 text-center text-sm text-muted-foreground">
      {!cabinet.control_online
        ? "The cabinet is offline."
        : devices.length
          ? "Waiting for ITAIKO settings…"
          : "No ITAIKO drum is connected."}
    </div>
  {:else}
    <section class="grid gap-3">
      <div>
        <h4 class="text-sm font-medium">Sensitivity</h4>
        <p class="text-xs text-muted-foreground">Higher thresholds require a harder hit.</p>
      </div>

      <Label class="flex items-center justify-between rounded-md border bg-muted/30 px-3 py-2 font-normal">
        <span>
          <span class="block text-sm font-medium">Double-input thresholds</span>
          <span class="block text-xs text-muted-foreground">Use separate light and heavy hit thresholds.</span>
        </span>
        <Switch
          checked={(draft["9"] ?? 0) !== 0}
          onCheckedChange={(checked) => setValue(9, checked ? 1 : 0, 1)}
          disabled={busy}
        />
      </Label>

      <div class="grid gap-3 lg:grid-cols-2">
        {#each pads as pad (pad.name)}
          <div class="grid gap-3 rounded-lg border p-3">
            <h5 class="text-sm font-medium">{pad.name}</h5>
            <div class="grid gap-1.5">
              <div class="flex items-center justify-between text-xs"><span>Light threshold</span><span class="font-mono">{draft[String(pad.light)]}</span></div>
              <div class="flex gap-3">
                <input class="min-w-0 flex-1 accent-primary" type="range" min="0" max="4095" value={draft[String(pad.light)]} disabled={busy} oninput={(event) => inputValue(pad.light, 4095, event)} />
                <Input class="w-24 font-mono" type="number" min="0" max="4095" value={draft[String(pad.light)]} disabled={busy} oninput={(event) => inputValue(pad.light, 4095, event)} />
              </div>
            </div>
            {#if (draft["9"] ?? 0) !== 0}
              <div class="grid gap-1.5">
                <div class="flex items-center justify-between text-xs"><span>Heavy threshold</span><span class="font-mono">{draft[String(pad.heavy)]}</span></div>
                <div class="flex gap-3">
                  <input class="min-w-0 flex-1 accent-primary" type="range" min="0" max="4095" value={draft[String(pad.heavy)]} disabled={busy} oninput={(event) => inputValue(pad.heavy, 4095, event)} />
                  <Input class="w-24 font-mono" type="number" min="0" max="4095" value={draft[String(pad.heavy)]} disabled={busy} oninput={(event) => inputValue(pad.heavy, 4095, event)} />
                </div>
              </div>
            {/if}
            <div class="grid gap-1.5">
              <div class="flex items-center justify-between text-xs"><span>Cutoff</span><span class="font-mono">{draft[String(pad.cutoff)]}</span></div>
              <div class="flex gap-3">
                <input class="min-w-0 flex-1 accent-primary" type="range" min="0" max="4095" value={draft[String(pad.cutoff)]} disabled={busy} oninput={(event) => inputValue(pad.cutoff, 4095, event)} />
                <Input class="w-24 font-mono" type="number" min="0" max="4095" value={draft[String(pad.cutoff)]} disabled={busy} oninput={(event) => inputValue(pad.cutoff, 4095, event)} />
              </div>
            </div>
          </div>
        {/each}
      </div>
    </section>

    <section class="grid gap-3 border-t pt-4">
      <div>
        <h4 class="text-sm font-medium">Timings</h4>
        <p class="text-xs text-muted-foreground">All values are milliseconds.</p>
      </div>
      <div class="grid gap-2 sm:grid-cols-2 xl:grid-cols-3">
        {#each timings as timing (timing.key)}
          <Label class="grid gap-1 rounded-lg border p-3 font-normal">
            <span class="text-sm font-medium">{timing.name}</span>
            <span class="text-xs text-muted-foreground">{timing.help}</span>
            <Input class="mt-1 font-mono" type="number" min="0" max={timing.max} value={draft[String(timing.key)]} disabled={busy} oninput={(event) => inputValue(timing.key, timing.max, event)} />
          </Label>
        {/each}
      </div>
    </section>
  {/if}
</div>
