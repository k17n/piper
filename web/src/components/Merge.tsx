import { useState } from "react";
import { useMutation, useQuery, useQueryClient } from "@tanstack/react-query";
import { GitMerge, Undo2 } from "lucide-react";
import { api, normalizeFilters, type Application } from "../lib/api";
import { stageColor, stageLabel } from "../lib/stages";
import { Button, StageBadge, cx, fmtDate } from "./ui";

const SHOWN = 8;

const roleLabel = (role: string) => role || "Role not stated";

/** Same company first, then the most recently active. */
function candidates(app: Application, all: Application[], search: string) {
  const words = search.trim().toLowerCase();
  const same = (a: Application) => a.company.toLowerCase() === app.company.toLowerCase();
  return all
    .filter((a) => a.id !== app.id && (!words || `${a.company} ${a.role}`.toLowerCase().includes(words)))
    .sort((a, b) => Number(same(b)) - Number(same(a)) || b.last_event_at.localeCompare(a.last_event_at));
}

function Preview({
  app,
  source,
  onBack,
  onMerged,
}: {
  app: Application;
  source: Application;
  onBack: () => void;
  onMerged: (a: Application) => void;
}) {
  const qc = useQueryClient();
  const roles = [...new Set([app.role, source.role].filter(Boolean))];
  const [role, setRole] = useState(roles[0] ?? "");
  const preview = useQuery({
    queryKey: ["merge-preview", app.id, source.id, role],
    queryFn: () => api.mergePreview(app.id, source.id, role),
    gcTime: 0,
  });
  const merge = useMutation({
    mutationFn: () => api.merge(app.id, { source_id: source.id, role }),
    onSuccess: (a) => {
      qc.invalidateQueries();
      onMerged(a);
    },
  });
  const result = preview.data;
  const error = (preview.error ?? merge.error) as Error | null;

  return (
    <div className="flex flex-col gap-3">
      <p className="text-sm text-ink-2">
        <span className="font-medium text-ink">
          {source.company} · {roleLabel(source.role)}
        </span>{" "}
        will be merged into this application.
      </p>
      {roles.length > 1 && (
        <fieldset className="flex flex-col gap-1 text-sm">
          <legend className="mb-1 text-xs text-muted">Role title to keep</legend>
          {roles.map((r) => (
            <label key={r} className="flex items-center gap-2 text-ink">
              <input type="radio" name="merge-role" checked={role === r} onChange={() => setRole(r)} />
              {r}
            </label>
          ))}
        </fieldset>
      )}
      {result && (
        <div className="rounded-lg bg-surface-2 px-3 py-2">
          <div className="mb-1.5 flex items-center justify-between gap-2 text-xs text-muted">
            <span>After merging</span>
            <StageBadge stage={result.current_stage} override={result.manual_override} />
          </div>
          <ol className="flex flex-col gap-1">
            {result.events.map((e, i) => (
              <li key={i} className="flex items-center gap-2 text-xs">
                <span className="h-2 w-2 shrink-0 rounded-full" style={{ background: stageColor(e.stage) }} />
                <span className="w-24 shrink-0 text-ink">{stageLabel(e.stage)}</span>
                <span className="tabular w-24 shrink-0 text-ink-2">{fmtDate(e.occurred_at)}</span>
                <span className="min-w-0 flex-1 truncate text-muted">{e.subject ?? (e.note || "Added by hand")}</span>
              </li>
            ))}
          </ol>
        </div>
      )}
      {error && <div className="text-xs text-negative">{error.message}</div>}
      <div className="flex gap-2">
        <Button variant="primary" onClick={() => merge.mutate()} disabled={!result || merge.isPending}>
          Merge
        </Button>
        <Button onClick={onBack}>Back</Button>
      </div>
    </div>
  );
}

function Picker({ app, onMerged, onClose }: { app: Application; onMerged: (a: Application) => void; onClose: () => void }) {
  const [search, setSearch] = useState("");
  const [source, setSource] = useState<Application | null>(null);
  const everything = normalizeFilters({ range: "all" });
  const { data, isLoading, error } = useQuery({
    queryKey: ["applications", everything],
    queryFn: () => api.applications(everything),
  });
  const found = candidates(app, data ?? [], search);

  return (
    <div className="mb-5 rounded-xl border border-line p-3">
      {source ? (
        <Preview app={app} source={source} onBack={() => setSource(null)} onMerged={onMerged} />
      ) : (
        <div className="flex flex-col gap-2">
          <div className="flex gap-2">
            <input
              autoFocus
              value={search}
              onChange={(e) => setSearch(e.target.value)}
              onKeyDown={(e) => e.key === "Escape" && onClose()}
              placeholder="Search company or role to merge in"
              className="h-8 min-w-0 flex-1 px-2 text-sm"
              aria-label="Search applications to merge"
            />
            <Button onClick={onClose}>Cancel</Button>
          </div>
          {isLoading && <div className="skeleton h-10 rounded-lg" />}
          {error && <div className="text-xs text-negative">{(error as Error).message}</div>}
          {data && found.length === 0 && <div className="px-1 text-sm text-ink-2">No matching applications.</div>}
          {found.slice(0, SHOWN).map((a) => (
            <button
              key={a.id}
              onClick={() => setSource(a)}
              className="flex items-center justify-between gap-2 rounded-lg px-2 py-1.5 text-left hover:bg-surface-2"
            >
              <span className="min-w-0">
                <span className="block truncate text-sm font-medium text-ink">
                  {a.company} · {roleLabel(a.role)}
                </span>
                <span className="block text-xs text-muted">Last update {fmtDate(a.last_event_at)}</span>
              </span>
              <StageBadge stage={a.stage} override={a.manual_override} />
            </button>
          ))}
          {found.length > SHOWN && (
            <div className="px-1 text-xs text-muted">{found.length - SHOWN} more. Search to narrow the list.</div>
          )}
        </div>
      )}
    </div>
  );
}

export function Merge({ app, onChanged }: { app: Application; onChanged: (a: Application) => void }) {
  const qc = useQueryClient();
  const [open, setOpen] = useState(false);
  const { data: merges } = useQuery({ queryKey: ["merges", app.id], queryFn: () => api.merges(app.id) });
  const undo = useMutation({
    mutationFn: () => api.unmerge(app.id),
    onSuccess: (r) => {
      qc.invalidateQueries();
      onChanged(r.application);
    },
  });
  const latest = merges?.[0];

  return (
    <>
      <div className={cx("ml-1 flex flex-wrap items-center gap-2", open ? "mb-2" : "mb-5")}>
        {!open && (
          <Button variant="outline" className="gap-1" onClick={() => setOpen(true)}>
            <GitMerge size={14} /> Merge with…
          </Button>
        )}
        {latest && !open && (
          <>
            <Button variant="outline" className="gap-1" onClick={() => undo.mutate()} disabled={undo.isPending}>
              <Undo2 size={14} /> Unmerge
            </Button>
            <span className="min-w-0 truncate text-xs text-muted">
              {latest.company} · {roleLabel(latest.role)}, merged {fmtDate(latest.merged_at)}
            </span>
          </>
        )}
        {undo.error && <span className="text-xs text-negative">{(undo.error as Error).message}</span>}
      </div>
      {open && (
        <Picker
          app={app}
          onClose={() => setOpen(false)}
          onMerged={(a) => {
            setOpen(false);
            onChanged(a);
          }}
        />
      )}
    </>
  );
}
