"use client";

import { useCallback, useEffect, useState } from "react";
import { AlertCircle, KeyRound, LoaderCircle, RefreshCw, ShieldCheck, Trash2 } from "lucide-react";

async function readResponse(response) {
  const raw = await response.text();
  try {
    const payload = raw ? JSON.parse(raw) : {};
    if (payload && typeof payload === "object" && payload.detail && !payload.error) {
      payload.error = String(payload.detail);
    }
    return payload;
  } catch {
    return { error: raw || "Phản hồi không hợp lệ" };
  }
}

export default function UserMaiVideoImageApiKeyPanel() {
  const [apiKey, setApiKey] = useState("");
  const [configured, setConfigured] = useState(false);
  const [maskedKey, setMaskedKey] = useState("");
  const [loading, setLoading] = useState(true);
  const [saving, setSaving] = useState(false);
  const [deleting, setDeleting] = useState(false);
  const [error, setError] = useState("");
  const [notice, setNotice] = useState("");

  const loadStatus = useCallback(async () => {
    setLoading(true);
    setError("");
    try {
      const response = await fetch("/api/user/maivideo-image-api-key", { cache: "no-store" });
      const payload = await readResponse(response);
      if (!response.ok) throw new Error(payload.error || "Không thể tải trạng thái API key MaiVideo");
      setConfigured(Boolean(payload.configured));
      setMaskedKey(String(payload.masked_key || ""));
    } catch (loadError) {
      setError(loadError?.message || "Không thể tải trạng thái API key MaiVideo");
    } finally {
      setLoading(false);
    }
  }, []);

  useEffect(() => {
    const timer = window.setTimeout(() => void loadStatus(), 0);
    return () => window.clearTimeout(timer);
  }, [loadStatus]);

  async function saveKey(event) {
    event.preventDefault();
    const value = apiKey.trim();
    if (!value || value.length > 512) {
      setError("API key cần có từ 1 đến 512 ký tự.");
      return;
    }
    setSaving(true);
    setError("");
    setNotice("");
    try {
      const response = await fetch("/api/user/maivideo-image-api-key", {
        method: "PUT",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify({ api_key: value })
      });
      const payload = await readResponse(response);
      if (!response.ok) throw new Error(payload.error || "Không thể lưu API key MaiVideo");
      setConfigured(Boolean(payload.configured));
      setMaskedKey(String(payload.masked_key || ""));
      setApiKey("");
      setNotice("Đã lưu API key mã hóa cho tài khoản MaiVideo này.");
    } catch (saveError) {
      setError(saveError?.message || "Không thể lưu API key MaiVideo");
    } finally {
      setSaving(false);
    }
  }

  async function deleteKey() {
    if (!window.confirm("Xóa API key MaiVideo riêng của tài khoản này?")) return;
    setDeleting(true);
    setError("");
    setNotice("");
    try {
      const response = await fetch("/api/user/maivideo-image-api-key", { method: "DELETE" });
      const payload = await readResponse(response);
      if (!response.ok) throw new Error(payload.error || "Không thể xóa API key MaiVideo");
      setConfigured(false);
      setMaskedKey("");
      setNotice("Đã xóa key riêng.");
    } catch (deleteError) {
      setError(deleteError?.message || "Không thể xóa API key MaiVideo");
    } finally {
      setDeleting(false);
    }
  }

  return (
    <div className="panel settings-panel full-settings user-api-panel">
      <div className="panel-heading">
        <div><div className="panel-kicker">MAIVIDEO IMAGE API</div><h2>API key tạo ảnh riêng</h2></div>
        <KeyRound size={18} className="heading-icon" />
      </div>
      <p className="settings-copy">API key được mã hóa phía server Studio và gắn với tài khoản MaiVideo đang đăng nhập. Key này dùng cho bước tạo ảnh chì đen trắng từ ảnh tham chiếu; nếu chưa lưu key, Studio dùng API key MaiVideo cấu hình phía server hoặc phiên MaiVideo đang đăng nhập.</p>

      <div className="user-api-active-limit">
        <span>
          {loading
            ? "Đang kiểm tra key đã lưu..."
            : configured
              ? "Đã có key riêng" + (maskedKey ? ": " + maskedKey : "")
              : "Chưa có key riêng. Studio dùng API key cấu hình phía server hoặc phiên MaiVideo hiện tại."}
        </span>
        <button className="mini-action" type="button" onClick={loadStatus} disabled={loading || saving || deleting} title="Tải lại trạng thái">
          {loading ? <LoaderCircle size={14} className="spin" /> : <RefreshCw size={14} />} Làm mới
        </button>
      </div>

      <form className="user-api-create maivideo-image-api-form" onSubmit={saveKey}>
        <label htmlFor="user-maivideo-image-api-key">{configured ? "Nhập key mới để thay thế" : "MaiVideo API key"}</label>
        <input
          id="user-maivideo-image-api-key"
          type="password"
          value={apiKey}
          onChange={(event) => setApiKey(event.target.value)}
          maxLength={512}
          autoComplete="new-password"
          placeholder="Dán API key MaiVideo"
          disabled={saving || deleting}
        />
        <button className="button button-submit" type="submit" disabled={saving || deleting || loading || !apiKey.trim()}>
          {saving ? <LoaderCircle size={15} className="spin" /> : <KeyRound size={15} />}
          {saving ? "Đang lưu..." : configured ? "Cập nhật key" : "Lưu API key"}
        </button>
        {configured ? <button className="mini-action mini-action-danger" type="button" onClick={deleteKey} disabled={saving || deleting || loading}>
          {deleting ? <LoaderCircle size={14} className="spin" /> : <Trash2 size={14} />}
          {deleting ? "Đang xóa..." : "Xóa key riêng"}
        </button> : null}
      </form>

      {error ? <div className="user-api-message user-api-error"><AlertCircle size={15} /><span>{error}</span></div> : null}
      {notice ? <div className="user-api-message user-api-notice"><ShieldCheck size={15} /><span>{notice}</span></div> : null}
    </div>
  );
}
