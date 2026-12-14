import { useState, type FormEvent } from "react";
import { api, type Provision } from "../api";
import { StubTemplateSelect } from "./StubTemplateSelect";

/** Reinstall from zero on the same server: the hosting reinstalls the OS (the IP stays), the admin runs its install
 * again and the node of the main panel switches over. A new server instead of the old one is «Заменить». */
export function ReinstallDialog({
  job,
  provider,
  providerTitle,
  onClose,
  onStarted,
}: {
  job: Provision;
  provider: string;
  providerTitle: string;
  onClose: () => void;
  onStarted: () => void;
}) {
  // older servers had no decoy page: offer the admin's current one
  const [siteTemplate, setSiteTemplate] = useState<string | null>(job.legacy_install ? null : job.site_template);
  // servers made by an older version re-run their old cloud-init install after an OS reinstall (VDSina excepted)
  const legacy = job.legacy_install && provider !== "vdsina";
  const [busy, setBusy] = useState(false);
  const [error, setError] = useState("");

  const submit = async (e: FormEvent) => {
    e.preventDefault();
    setBusy(true);
    setError("");
    try {
      await api.reinstallProvision(job.id, { in_place: true, plan: "", plan_label: "", site_template: siteTemplate ?? "" });
      onStarted();
    } catch (err) {
      setError((err as Error).message);
      setBusy(false);
    }
  };

  return (
    <div className="modal-backdrop" onMouseDown={(e) => e.target === e.currentTarget && !busy && onClose()}>
      <form className="modal modal-wide" onSubmit={submit}>
        <div className="modal-head">
          <h2>Переустановить «{job.name}» с нуля</h2>
          <button type="button" className="btn btn-small" onClick={onClose} disabled={busy}>
            ✕
          </button>
        </div>

        {legacy ? (
          <div className="notice notice-warn small">
            Этот сервер создан прежней версией админки. После переустановки ОС {providerTitle} запустит тот скрипт, с которым сервер создавался:
            3x-ui встанет с прежними логином и паролем, но без сайта-заглушки. Чтобы получить штатную установку целиком, нажмите «Заменить»: вместо
            этого сервера будет заказан новый.
          </div>
        ) : (
          <div className="notice notice-info small">
            1. {providerTitle} переустановит ОС ({job.os_label}) на этом же сервере: диск будет стёрт, IP {job.ip} и тариф останутся прежними.
            <br />
            2. Админка выполнит штатную установку, как у нового сервера: Docker, 3x-ui с новыми логином и паролем, сайт-заглушка и сертификат
            Let's Encrypt, — и переключит на неё узел основной панели: инбаунды и клиенты сохранятся.
            <br />
            Пока идёт переустановка (обычно 5–10 минут), VPN на этом сервере не работает. Новый сервер вместо этого — кнопка «Заменить».
          </div>
        )}

        {!legacy && <StubTemplateSelect value={siteTemplate} onChange={setSiteTemplate} />}

        {error && <div className="notice notice-bad small">{error}</div>}

        <div className="modal-actions">
          <span className="spacer" />
          <button type="button" className="btn" onClick={onClose} disabled={busy}>
            Отмена
          </button>
          <button type="submit" className="btn btn-primary" disabled={busy}>
            {busy ? "Запускаю…" : "Переустановить"}
          </button>
        </div>
      </form>
    </div>
  );
}
