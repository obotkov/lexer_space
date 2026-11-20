import { useEffect, useMemo, useRef, useState, type FormEvent } from "react";
import { api, type Cascade, type CascadeCheck, type CascadePanel, type Node, type Overview } from "../api";
import { CopyButton } from "./ui";

const label = (n: Node) => n.remark || `#${n.id}`;

/** Connects whose clients enter on one server and go out to the internet from another. */
export function Cascades({ data, onChanged }: { data: Overview; onChanged: () => void }) {
  const [panels, setPanels] = useState<CascadePanel[] | null>(null);
  const [cascades, setCascades] = useState<Cascade[]>([]);
  const [editing, setEditing] = useState<Cascade | "new" | null>(null);
  const [checks, setChecks] = useState<Record<number, CascadeCheck | "busy">>({});
  const [busy, setBusy] = useState(0);
  const [error, setError] = useState("");

  const load = async () => {
    try {
      const view = await api.cascades();
      setPanels(view.panels);
      setCascades(view.cascades);
    } catch (e) {
      setError((e as Error).message);
    }
  };

  useEffect(() => {
    load();
  }, []);

  const changed = async () => {
    await load();
    await onChanged();
  };

  const check = async (c: Cascade) => {
    setChecks((s) => ({ ...s, [c.id]: "busy" }));
    try {
      const result = await api.checkCascade(c.id);
      setChecks((s) => ({ ...s, [c.id]: result }));
    } catch (e) {
      setChecks((s) => ({ ...s, [c.id]: { ok: false, via: "", error: (e as Error).message } }));
    }
  };

  const remove = async (c: Cascade) => {
    if (!confirm(`Убрать каскад ${c.entry_name} → ${c.exit_name}? Коннекты снова будут выходить в интернет со своего сервера, служебный коннект на ${c.exit_name} удалится. Xray на ${c.entry_name} перезапустится, клиенты переподключатся.`)) return;
    setBusy(c.id);
    setError("");
    try {
      const { problems } = await api.deleteCascade(c.id);
      if (problems.length) setError(problems.join(". "));
      await changed();
    } catch (e) {
      setError((e as Error).message);
    } finally {
      setBusy(0);
    }
  };

  const byId = useMemo(() => new Map(data.nodes.map((n) => [`${n.panel_id}:${n.id}`, n])), [data.nodes]);
  const canAdd = !!panels?.some((p) => p.servers.length > 1);

  return (
    <section className="cascades">
      <div className="section-head">
        <h2 className="section-title">Каскады: вход и выход на разных серверах</h2>
        {canAdd && (
          <button className="btn btn-small" onClick={() => setEditing("new")}>
            + Каскад
          </button>
        )}
      </div>
      <div className="muted small cascade-intro">
        Клиент подключается к серверу входа, а в интернет его трафик выходит с другого сервера. Сайты и проверки видят адрес выхода, а на нём нет коннектов для клиентов.
        Вход и выход связывает служебный коннект VLESS REALITY, его создаёт админка.
      </div>
      {error && <div className="notice notice-bad small">{error}</div>}
      {panels && !canAdd && cascades.length === 0 && (
        <div className="muted small">Для каскада нужна главная панель 3x-ui v3 хотя бы с одним узлом: вход и выход должны быть на разных серверах.</div>
      )}
      {cascades.length > 0 && (
        <div className="cascade-grid">
          {cascades.map((c) => {
            const result = checks[c.id];
            const connects = c.inbound_ids.map((id) => byId.get(`${c.panel_id}:${id}`)).filter((n): n is Node => !!n);
            return (
              <div key={c.id} className="card cascade-card">
                <div className="card-head">
                  <div className="strong">
                    {c.entry_name} → {c.exit_name}
                  </div>
                  <span className={`badge ${c.error ? "badge-expired" : c.applied_at ? "badge-active" : "badge-disabled"}`}>
                    {c.error ? "Ошибка" : c.applied_at ? "Работает" : "Настраивается"}
                  </span>
                </div>
                <div className="cascade-path small">
                  <div>
                    <span className="muted">Вход:</span> {c.entry_name}
                    {c.entry_ip && <span className="muted mono"> {c.entry_ip}</span>}
                  </div>
                  <div>
                    <span className="muted">Выход в интернет:</span> {c.exit_name}
                    {c.exit_ip && <span className="muted mono"> {c.exit_ip}</span>}
                  </div>
                </div>
                <div className="small">
                  <span className="muted">Коннекты:</span> {connects.length ? connects.map(label).join(", ") : `${c.inbound_ids.length} шт.`}
                </div>
                <div className="muted small">
                  {c.ru_direct ? `Российские сайты открываются напрямую с ${c.entry_name}` : "Все сайты открываются через выход"}
                </div>
                {c.error && <div className="error-text small">{c.error}</div>}
                {result && result !== "busy" && (
                  <div className={`small ${result.ok ? "" : "error-text"}`}>
                    {result.ok ? (
                      <>
                        Через «{result.via}» сайты видят адрес <span className="mono strong">{result.ip}</span>
                        {c.exit_ip && result.ip === c.exit_ip && " — это сервер выхода"}
                        {c.entry_ip && result.ip === c.entry_ip && " — это сервер входа: каскад не работает"}
                      </>
                    ) : (
                      `Проверка не прошла${result.via ? ` (через «${result.via}»)` : ""}: ${result.error}`
                    )}
                  </div>
                )}
                {c.firewall.length > 0 && (
                  <details className="cascade-firewall small">
                    <summary>Закрыть порт выхода для всех, кроме входа</summary>
                    <div className="muted">
                      Служебный коннект на {c.exit_name} слушает порт {c.exit_port}. Админка не заходит на серверы по SSH, поэтому файрвол настраивается вручную: выполните на {c.exit_name}
                      {" "}(ufw должен быть включён). Каскад работает и без этого, но тогда порт виден всем.
                    </div>
                    <pre className="log">{c.firewall.join("\n")}</pre>
                    <CopyButton text={c.firewall.join("\n")} label="Скопировать команды" />
                  </details>
                )}
                <div className="card-actions">
                  <button className="btn btn-small" onClick={() => check(c)} disabled={result === "busy" || !!busy}>
                    {result === "busy" ? "Проверяю…" : "Проверить IP выхода"}
                  </button>
                  <button className="btn btn-small" onClick={() => setEditing(c)} disabled={!!busy}>
                    Изменить
                  </button>
                  <button className="btn btn-small btn-danger" onClick={() => remove(c)} disabled={!!busy}>
                    {busy === c.id ? "Убираю…" : "Убрать"}
                  </button>
                </div>
              </div>
            );
          })}
        </div>
      )}
      {editing && panels && (
        <CascadeDialog
          panels={panels.filter((p) => p.servers.length > 1)}
          nodes={data.nodes}
          cascades={cascades}
          initial={editing === "new" ? null : editing}
          onClose={() => setEditing(null)}
          onSaved={async () => {
            setEditing(null);
            await changed();
          }}
        />
      )}
    </section>
  );
}

function CascadeDialog({
  panels,
  nodes,
  cascades,
  initial,
  onClose,
  onSaved,
}: {
  panels: CascadePanel[];
  nodes: Node[];
  cascades: Cascade[];
  initial: Cascade | null;
  onClose: () => void;
  onSaved: () => void;
}) {
  const [panelId, setPanelId] = useState(initial?.panel_id ?? panels[0]?.id ?? 0);
  const panel = panels.find((p) => p.id === panelId);
  const firstEntry = panel?.servers.find((s) => !s.entry_reason && !cascades.some((c) => c.panel_id === panelId && c.entry_node_id === s.node_id));
  const [entry, setEntry] = useState(initial?.entry_node_id ?? firstEntry?.node_id ?? -1);
  const [exit, setExit] = useState(initial?.exit_node_id ?? -1);
  const [selected, setSelected] = useState<Set<number>>(new Set(initial?.inbound_ids ?? []));
  const [ruDirect, setRuDirect] = useState(initial?.ru_direct ?? true);
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");
  const [saved, setSaved] = useState<Cascade | null>(null);
  const allRef = useRef<HTMLInputElement>(null);

  // the entry's connects for clients: not another cascade's service connect
  const available = nodes.filter((n) => n.panel_id === panelId && n.node_id === entry && n.cascade?.role !== "exit");
  const chosen = available.filter((n) => selected.has(n.id));
  const allSelected = available.length > 0 && chosen.length === available.length;
  useEffect(() => {
    if (allRef.current) allRef.current.indeterminate = chosen.length > 0 && !allSelected;
  }, [chosen.length, allSelected]);

  const pickEntry = (nodeId: number) => {
    setEntry(nodeId);
    setSelected(new Set());
    if (exit === nodeId) setExit(-1);
  };

  const toggle = (id: number) =>
    setSelected((s) => {
      const next = new Set(s);
      if (next.has(id)) next.delete(id);
      else next.add(id);
      return next;
    });

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    if (entry < 0 || exit < 0 || !chosen.length) {
      setError("Выберите сервер входа, сервер выхода и хотя бы один коннект");
      return;
    }
    setBusy(true);
    setError("");
    try {
      const { cascade } = await api.saveCascade({ panel_id: panelId, entry_node_id: entry, exit_node_id: exit, inbound_ids: chosen.map((n) => n.id), ru_direct: ruDirect });
      if (cascade.error) setSaved(cascade);
      else onSaved();
    } catch (err) {
      setError((err as Error).message);
    } finally {
      setBusy(false);
    }
  };

  const taken = (nodeId: number) => !initial && cascades.some((c) => c.panel_id === panelId && c.entry_node_id === nodeId);

  return (
    <div className="modal-backdrop" onMouseDown={(e) => e.target === e.currentTarget && !busy && onClose()}>
      <form className="modal modal-wide" onSubmit={submit}>
        <div className="modal-head">
          <h2>{initial ? `Каскад ${initial.entry_name} → ${initial.exit_name}` : "Новый каскад"}</h2>
          <button type="button" className="btn btn-small" onClick={onClose} disabled={busy}>
            ✕
          </button>
        </div>

        {panels.length > 1 && !initial && (
          <label className="field">
            <span>Главная панель</span>
            <select
              className="input"
              value={panelId}
              onChange={(e) => {
                setPanelId(Number(e.target.value));
                setEntry(-1);
                setExit(-1);
                setSelected(new Set());
              }}
            >
              {panels.map((p) => (
                <option key={p.id} value={p.id}>
                  {p.name}
                </option>
              ))}
            </select>
          </label>
        )}

        <div className="field-row">
          <label className="field">
            <span>Сервер входа: к нему подключаются клиенты</span>
            <select className="input" value={entry} disabled={!!initial} onChange={(e) => pickEntry(Number(e.target.value))}>
              <option value={-1}>Выберите сервер</option>
              {panel?.servers.map((s) => (
                <option key={s.node_id} value={s.node_id} disabled={!!s.entry_reason || taken(s.node_id)}>
                  {s.name}
                  {s.node_id === 0 ? " (главный сервер)" : ""}
                  {s.entry_reason ? " — подключён вручную" : taken(s.node_id) ? " — уже вход другого каскада" : ""}
                </option>
              ))}
            </select>
          </label>
          <label className="field">
            <span>Сервер выхода: с его адреса трафик уходит в интернет</span>
            <select className="input" value={exit} onChange={(e) => setExit(Number(e.target.value))}>
              <option value={-1}>Выберите сервер</option>
              {panel?.servers
                .filter((s) => s.node_id !== entry)
                .map((s) => (
                  <option key={s.node_id} value={s.node_id}>
                    {s.name}
                    {s.node_id === 0 ? " (главный сервер)" : ""}
                  </option>
                ))}
            </select>
          </label>
        </div>
        {panel?.servers.some((s) => s.entry_reason) && (
          <small className="muted">
            Входом может быть главный сервер или сервер, установленный через админку: админка меняет настройки Xray на самом сервере входа. У серверов, подключённых к панели вручную,
            доступа к ним нет.
          </small>
        )}

        {entry >= 0 && (
          <div className="field">
            <div className="field-head">
              <span>Коннекты входа, которые пойдут через выход</span>
              {available.length > 1 && (
                <label className="checkbox small">
                  <input ref={allRef} type="checkbox" checked={allSelected} onChange={() => setSelected(allSelected ? new Set() : new Set(available.map((n) => n.id)))} />
                  Выбрать все ({chosen.length ? `${chosen.length} из ` : ""}
                  {available.length})
                </label>
              )}
            </div>
            {available.length === 0 ? (
              <div className="muted">На этом сервере нет коннектов</div>
            ) : (
              <div className="node-picker">
                {available.map((n) => (
                  <label key={n.id} className={`checkbox node-option ${n.enable ? "" : "row-muted"}`}>
                    <input type="checkbox" checked={selected.has(n.id)} onChange={() => toggle(n.id)} />
                    <span>
                      {label(n)} <span className="tag">{n.protocol}</span>
                      <span className="muted small">:{n.port}</span>
                      {!n.enable && <span className="muted small"> (выключен)</span>}
                    </span>
                  </label>
                ))}
              </div>
            )}
            <small className="muted">Остальные коннекты сервера выходят в интернет как раньше, со своего адреса.</small>
          </div>
        )}

        <label className="checkbox">
          <input type="checkbox" checked={ruDirect} onChange={(e) => setRuDirect(e.target.checked)} />
          Российские сайты открывать напрямую с сервера входа
        </label>
        <small className="muted">Домены .ru, .su, .рф, известные российские сервисы и российские IP. Так быстрее, и эти сайты видят российский адрес, а не зарубежный.</small>

        <div className="notice notice-info small">
          При сохранении админка создаст служебный коннект на сервере выхода и поменяет настройки Xray на сервере входа. Xray там перезапустится, клиенты переподключатся за пару
          секунд.
        </div>
        {error && <div className="notice notice-bad">{error}</div>}
        {saved && (
          <div className="notice notice-warn small">
            Каскад сохранён, но пока не заработал: {saved.error}. Админка будет повторять попытки каждые 5 минут.
          </div>
        )}

        <div className="modal-actions">
          <span className="spacer" />
          {saved ? (
            <button type="button" className="btn btn-primary" onClick={onSaved}>
              Закрыть
            </button>
          ) : (
            <>
              <button type="button" className="btn" onClick={onClose} disabled={busy}>
                Отмена
              </button>
              <button type="submit" className="btn btn-primary" disabled={busy}>
                {busy ? "Настраиваю…" : "Сохранить"}
              </button>
            </>
          )}
        </div>
      </form>
    </div>
  );
}
