"use client";

import {
  ArrowUpRight,
  CheckCircle2,
  CircleAlert,
  Download,
  Filter,
  FileUp,
  Image as ImageIcon,
  ImagePlus,
  Info,
  Link2,
  LoaderCircle,
  Play,
  PowerOff,
  RefreshCw,
  RotateCcw,
  Search,
  Send,
  Sparkles,
  Trash2,
  Video,
  Upload,
  X,
} from "lucide-react";
import Image from "next/image";
import { useCallback, useEffect, useMemo, useRef, useState } from "react";
import { createPortal } from "react-dom";
import { createHistoryRequestCoordinator } from "@/lib/history-request-coordinator";
import {
  CLIENT_MAX_RAW_INPUT_BYTES,
  compressReferenceImageFiles,
} from "@/lib/client-reference-image-compression";

const ACTIVE_STATUSES = new Set(["queued", "submitting", "processing"]);
const RECREATABLE_STATUSES = new Set(["failed", "cancelled", "completed"]);
const RATIOS = ["9:16", "16:9", "1:1", "4:3", "3:4"];
const DURATIONS = Array.from({ length: 26 }, (_, index) => index + 5);
const MAX_MUSE_PROMPT_CHARS = 20000;
const IMAGE_HISTORY_PAGE_SIZE = 200;
const FLOW_IMAGE_MODELS = [
  { value: "flow-nano-banana-3", label: "Nano Banana 3" },
  { value: "flow-nano-banana-2-1", label: "Nano Banana 2.1" },
  { value: "flow-nano-banana-2-lite", label: "Nano Banana 2 Lite" },
];

function splitFlowPrompts(value) {
  return String(value || "")
    .split(/\r?\n\s*---+\s*\r?\n/)
    .map((prompt) => prompt.trim())
    .filter(Boolean);
}

function flowModelLabel(model) {
  return FLOW_IMAGE_MODELS.find((item) => item.value === model)?.label || "Google Flow";
}

function isMuseVideoRefusal(job) {
  return job?.status === "failed" && ["MUSE_VIDEO_SAFETY_BLOCKED", "MUSE_VIDEO_REFUSED"].includes(job.failure_code);
}

function canRetryMuseJob(job) {
  if (isMuseVideoRefusal(job)) return false;
  if (job?.failure_code === "MUSE_RENDER_PENDING_NO_THREAD") return false;
  if (job?.media_type !== "video") return true;
  return DURATIONS.includes(Number(job?.duration || 10));
}

function maiVideoHeaders() {
  if (typeof window === "undefined") return { Accept: "application/json" };
  const headers = { Accept: "application/json" };
  const token = window.sessionStorage.getItem("dola-maivideo-auth-token")
    || window.localStorage.getItem("authToken")
    || window.sessionStorage.getItem("authToken")
    || "";
  const sessionId = window.localStorage.getItem("accountSessionId")
    || window.sessionStorage.getItem("accountSessionId")
    || window.sessionStorage.getItem("publicToolSessionId")
    || window.localStorage.getItem("sessionId")
    || window.sessionStorage.getItem("sessionId")
    || "";
  if (token) headers["X-MaiVideo-Auth-Token"] = token;
  if (sessionId) headers["X-MaiVideo-Session-ID"] = sessionId;
  return headers;
}

function mediaItemKeys(item) {
  return [item?.id, item?.relative_path, item?.file_name, item?.file_url, item?.publicUrl, item?.public_url]
    .map((value) => String(value || "").trim())
    .filter(Boolean);
}

function mediaLibraryItemId(item) {
  return String(item?.id || item?.relative_path || item?.file_name || item?.publicUrl || item?.previewUrl || item?.file_url || "");
}

function mediaLibraryItemName(item) {
  return String(
    item?.title
      || item?.metadata?.title
      || item?.name
      || item?.originalFileName
      || item?.original_file_name
      || item?.file_name
      || "Ảnh tham chiếu"
  ).trim();
}

function uniqueReferenceImages(items) {
  const seen = new Set();
  return (Array.isArray(items) ? items : []).filter((item) => {
    const url = String(item?.url || "").trim();
    if (!url || seen.has(url)) return false;
    seen.add(url);
    return true;
  }).slice(0, 30);
}

function isImageFileLike(file) {
  const type = String(file?.type || "").toLowerCase();
  const name = String(file?.name || "").toLowerCase();
  return type.startsWith("image/") || /\.(?:png|jpe?g|webp|gif|avif|bmp|tiff?)$/i.test(name);
}

function imageFileTransferKey(file) {
  return [
    String(file?.name || "").toLowerCase(),
    Number(file?.size || 0),
    String(file?.type || "").toLowerCase(),
  ].join("\u0000");
}

function transferImageFiles(transfer) {
  if (!transfer) return [];
  const found = [];
  const seen = new Set();
  const add = (file) => {
    if (!file || !isImageFileLike(file)) return;
    const key = imageFileTransferKey(file);
    if (seen.has(key)) return;
    seen.add(key);
    found.push(file);
  };
  Array.from(transfer.files || []).forEach(add);
  Array.from(transfer.items || []).forEach((item) => {
    if (item?.kind !== "file") return;
    try { add(item.getAsFile()); } catch { /* Clipboard providers can revoke an item while reading it. */ }
  });
  return found;
}

function transferImageUrls(transfer) {
  if (!transfer || typeof window === "undefined") return [];
  const urls = new Set();
  const add = (value, force = false) => {
    const candidate = String(value || "").trim().replace(/^<|>$/g, "");
    if (!candidate || candidate.startsWith("#")) return;
    try {
      const parsed = new URL(candidate, window.location.href);
      if (!/^https?:$/.test(parsed.protocol)) return;
      if (force || /\.(?:png|jpe?g|webp|gif|avif|bmp|tiff?)(?:$|[?#])/i.test(parsed.href)) {
        urls.add(parsed.href);
      }
    } catch { /* Ignore non-URL clipboard formats. */ }
  };
  const read = (type) => {
    try { return transfer.getData(type) || ""; } catch { return ""; }
  };

  for (const line of read("text/uri-list").split(/\r?\n/)) add(line, true);
  const html = read("text/html");
  if (html) {
    try {
      const document = new DOMParser().parseFromString(html, "text/html");
      document.querySelectorAll("img[src], img[data-src], source[src]").forEach((node) => {
        add(node.getAttribute("src") || node.getAttribute("data-src"), true);
      });
      document.querySelectorAll("a[href]").forEach((node) => add(node.getAttribute("href")));
    } catch { /* Some clipboard HTML fragments are incomplete; try the URI list instead. */ }
  }
  for (const line of read("text/plain").split(/\r?\n/)) {
    add(line, /^https?:\/\/\S+$/i.test(line.trim()));
  }
  return [...urls].slice(0, 30);
}

function mediaStatus(status) {
  const labels = {
    queued: "Đang chờ",
    submitting: "Đang gửi",
    processing: "Đang tạo",
    completed: "Hoàn tất",
    failed: "Lỗi",
    cancelled: "Đã dừng",
  };
  return labels[status] || "Chưa rõ";
}

function formatCreatedAt(value) {
  const numeric = Number(value || 0);
  const timestamp = numeric > 1e12 ? numeric : numeric * 1000;
  if (!timestamp) return "";
  return new Intl.DateTimeFormat("vi-VN", { dateStyle: "short", timeStyle: "short" }).format(timestamp);
}

function createdAtSortValue(value) {
  const numeric = Number(value || 0);
  if (!Number.isFinite(numeric)) return 0;
  return numeric > 1e12 ? numeric : numeric * 1000;
}

function MuseReferencePreview({ url, name, index }) {
  const [unavailable, setUnavailable] = useState(false);
  return (
    <a
      className="job-info-reference-preview"
      href={url}
      target="_blank"
      rel="noreferrer"
      title={`Mở ${name}`}
    >
      {unavailable ? (
        <span className="job-info-reference-unavailable"><CircleAlert size={13} />Không tải được ảnh</span>
      ) : (
        <Image
          src={url}
          alt={name || `Ảnh tham chiếu ${index + 1}`}
          width={180}
          height={180}
          loading="lazy"
          unoptimized
          onError={() => setUnavailable(true)}
        />
      )}
      <span>{name || `Ảnh tham chiếu ${index + 1}`}</span>
    </a>
  );
}

function getMuseResultPath(job) {
  const raw = String(job?.result_url || "").trim();
  if (!raw) return "";
  try {
    const parsed = new URL(raw, "http://localhost");
    const filename = parsed.pathname.split("/").pop() || "";
    if (!parsed.pathname.startsWith("/videos/muse/") || !/^muse_[a-f0-9]{32}\.(?:png|jpe?g|webp|avif|gif|mp4|webm|mov)$/i.test(filename)) {
      return "";
    }
    return parsed.pathname;
  } catch {
    return "";
  }
}

function getMuseConversationUrl(job) {
  const raw = String(job?.conversation_url || "").trim();
  if (!raw) return "";
  try {
    const parsed = new URL(raw);
    const host = parsed.hostname.toLowerCase();
    const segments = parsed.pathname.split("/").filter(Boolean);
    if (
      parsed.protocol !== "https:"
      || (host !== "muse.ai" && !host.endsWith(".muse.ai"))
      || segments.length !== 2
      || segments[0].toLowerCase() !== "thread"
      || !segments[1]
    ) return "";
    return parsed.href;
  } catch {
    return "";
  }
}

function getMuseResultFilename(job, ordinal = 1) {
  const path = getMuseResultPath(job);
  const extension = path.match(/\.(png|jpe?g|webp|avif|gif|mp4|webm|mov)$/i)?.[0] || (job?.media_type === "video" ? ".mp4" : ".png");
  const id = String(job?.id || `result-${ordinal}`).replace(/[^a-z0-9_-]/gi, "");
  return `muse-${job?.media_type === "video" ? "video" : "image"}-${id || ordinal}${extension}`;
}

function getMuseDownloadUrl(job, ordinal = 1) {
  const path = getMuseResultPath(job);
  if (!path) return "";
  const query = new URLSearchParams({
    download: "1",
    filename: getMuseResultFilename(job, ordinal),
    _: String(Date.now()),
  });
  return `${path}?${query.toString()}`;
}

function getFlowImagePath(job) {
  const raw = String(job?.result_url || "").trim();
  const id = String(job?.id || "").trim();
  if (!raw || !/^[a-f0-9]{32}$/i.test(id)) return "";
  try {
    const parsed = new URL(raw, "http://localhost");
    const filename = parsed.pathname.split("/").pop() || "";
    if (parsed.pathname === `/videos/flow-image-${id}.png`) return parsed.pathname;
    const host = parsed.hostname.toLowerCase();
    const trustedFlowHost = host === "flow-content.google"
      || ["google.com", "googleusercontent.com", "googleapis.com"].some((domain) => host === domain || host.endsWith(`.${domain}`));
    return parsed.protocol === "https:" && trustedFlowHost && filename ? parsed.href : "";
  } catch {
    return "";
  }
}

function getFlowImageFilename(job) {
  const id = String(job?.id || "").replace(/[^a-z0-9_-]/gi, "");
  return id ? `flow-image-${id}.png` : "";
}

function getFlowImageDownloadUrl(job) {
  const path = getFlowImagePath(job);
  if (!path) return "";
  const localPath = path.startsWith("/videos/flow-image-");
  if (!localPath) return path;
  const query = new URLSearchParams({
    download: "1",
    filename: getFlowImageFilename(job),
    _: String(Date.now()),
  });
  return `${path}?${query.toString()}`;
}

function FlowImagePreview({ job, onOpen, onRecover, recovering = false, disabled = false }) {
  const [unavailablePath, setUnavailablePath] = useState("");
  const imagePath = getFlowImagePath(job);

  if (imagePath && imagePath !== unavailablePath) {
    return (
      <div className="muse-job-preview muse-job-preview-image">
        <button className="muse-job-preview-open" type="button" onClick={onOpen} title="Xem ảnh và thông tin job Google Flow" aria-label="Xem ảnh Google Flow và thông tin job">
          <Image
            src={imagePath}
            alt="Ảnh Google Flow đã tạo"
            width={1600}
            height={1200}
            loading="lazy"
            unoptimized
            onError={() => setUnavailablePath(imagePath)}
          />
        </button>
      </div>
    );
  }

  return (
    <div className="muse-job-preview muse-job-preview-empty">
      <div className="muse-job-preview-empty-button muse-job-preview-empty-message" role="status">
        <ImageIcon size={19} />
        <strong>Chưa có tệp ảnh kết quả</strong>
        <span>Ảnh Flow không tải được hoặc đã hết hạn</span>
        {imagePath && onRecover ? (
          <button
            className="button button-secondary muse-flow-preview-recover"
            type="button"
            onClick={onRecover}
            disabled={recovering || disabled}
          >
            {recovering ? <LoaderCircle size={12} className="spin" /> : <RefreshCw size={12} />}
            {recovering ? "Đang khôi phục..." : "Khôi phục preview"}
          </button>
        ) : null}
      </div>
    </div>
  );
}

function MuseVideoOutput({ job, savedMetadata }) {
  const [browserMetadata, setBrowserMetadata] = useState(null);
  const [metadataError, setMetadataError] = useState(false);
  const videoRef = useRef(null);
  const videoPath = getMuseResultPath(job);
  const downloadUrl = getMuseDownloadUrl(job);
  const filename = getMuseResultFilename(job);
  const metadata = savedMetadata || browserMetadata;

  useEffect(() => {
    const video = videoRef.current;
    if (!video) return undefined;
    const captureMetadata = () => {
      if (video.readyState < 1 || !Number.isFinite(video.duration)) return;
      setBrowserMetadata({ duration: video.duration, width: video.videoWidth, height: video.videoHeight });
      setMetadataError(false);
    };
    video.addEventListener("loadedmetadata", captureMetadata);
    video.addEventListener("durationchange", captureMetadata);
    captureMetadata();
    return () => {
      video.removeEventListener("loadedmetadata", captureMetadata);
      video.removeEventListener("durationchange", captureMetadata);
    };
  }, [job.id, videoPath]);

  return (
    <div className="job-info-block">
      <div className="panel-kicker">VIDEO ĐÃ TẠO</div>
      {videoPath ? (
        <>
          <div className="job-info-grid job-info-output-grid">
            <div><span>Tệp kết quả</span><strong title={filename}>{filename}</strong></div>
            <div>
              <span>Thời lượng file</span>
              <strong>{metadata
                ? `${new Intl.NumberFormat("vi-VN", { maximumFractionDigits: 2 }).format(metadata.duration)}s`
                : metadataError ? "Không đọc được" : "Đang đọc…"}</strong>
            </div>
            <div>
              <span>Kích thước video</span>
              <strong>{metadata?.width && metadata?.height ? `${metadata.width} × ${metadata.height}` : metadataError ? "Không đọc được" : "Đang đọc…"}</strong>
            </div>
          </div>
          <div className="job-info-video-preview">
            <video
              ref={videoRef}
              className="job-info-video"
              src={videoPath}
              controls
              playsInline
              preload="metadata"
              aria-label="Video Muse đã tạo"
              onLoadedMetadata={(event) => {
                const video = event.currentTarget;
                setBrowserMetadata({ duration: video.duration, width: video.videoWidth, height: video.videoHeight });
                setMetadataError(false);
              }}
              onError={() => setMetadataError(true)}
            />
          </div>
          <div className="job-info-output-actions">
            <a className="job-info-output-link" href={videoPath} target="_blank" rel="noreferrer">
              <ArrowUpRight size={13} /> Mở video kết quả
            </a>
            {downloadUrl ? (
              <a className="job-info-output-link" href={downloadUrl} download={filename}>
                <Download size={13} /> Tải video
              </a>
            ) : null}
          </div>
        </>
      ) : (
        <div className="job-info-muted">
          {job.status === "failed" ? "Job Muse bị lỗi nên Gateway chưa lưu video để phát." : job.status === "completed" ? "Job báo hoàn tất nhưng Gateway chưa lưu đường dẫn video." : "Job này chưa có tệp video đầu ra."}
          {job.error ? <div>{job.error}</div> : null}
          {getMuseConversationUrl(job) ? <a className="job-info-output-link" href={getMuseConversationUrl(job)} target="_blank" rel="noreferrer"><Link2 size={13} /> Mở URL chat Muse</a> : null}
        </div>
      )}
    </div>
  );
}

function mergeMuseJobSnapshot(currentJobs, incomingJobs, retrySourceByTaskId, deletedJobIds) {
  const retryParents = new Set(retrySourceByTaskId.values());
  const replacementBySource = new Map();
  for (const [taskId, sourceId] of retrySourceByTaskId.entries()) {
    replacementBySource.set(sourceId, taskId);
  }
  const incoming = (Array.isArray(incomingJobs) ? incomingJobs : [])
    .filter((job) => job?.id)
    .filter((job) => !deletedJobIds.has(String(job.id)))
    .filter((job) => !retryParents.has(String(job.id)));
  const incomingById = new Map(incoming.map((job) => [String(job.id), job]));
  const ordered = [];
  const placedIds = new Set();

  for (const current of Array.isArray(currentJobs) ? currentJobs : []) {
    const id = String(current?.id || "");
    if (!id || deletedJobIds.has(id) || placedIds.has(id)) continue;

    if (retryParents.has(id)) {
      const replacementId = replacementBySource.get(id);
      const replacement = replacementId ? incomingById.get(replacementId) : null;
      if (replacement && !placedIds.has(replacementId)) {
        ordered.push({ ...current, ...replacement, id: replacementId });
        placedIds.add(replacementId);
        incomingById.delete(replacementId);
      }
      continue;
    }

    const refreshed = incomingById.get(id);
    if (refreshed) {
      ordered.push({ ...current, ...refreshed, id });
      placedIds.add(id);
      incomingById.delete(id);
    } else if (retrySourceByTaskId.has(id)) {
      // A poll that began before retry acceptance can omit the new row. Keep
      // the replacement in its existing slot until a newer snapshot includes it.
      ordered.push(current);
      placedIds.add(id);
    }
  }

  const newlyObserved = incoming.filter((job) => !placedIds.has(String(job.id)));
  return [...newlyObserved, ...ordered];
}

export default function MuseBatchStudio({ adminKey, isAdmin = false, mediaType = "image", historyOnly = false, onOpenQueue, onCreateSimilar, onQueueActionConsumed, queueAction = "", onMaiVideoUsageRefresh, videoProviderPicker, embedded = false, targetJobId = "", targetOwnerId = "" }) {
  const [promptDrafts, setPromptDrafts] = useState({ image: "", video: "" });
  const [imageProvider, setImageProvider] = useState("muse");
  const [flowModel, setFlowModel] = useState("flow-nano-banana-3");
  const [duration, setDuration] = useState(10);
  const [ratio, setRatio] = useState("9:16");
  const [referenceImageMode, setReferenceImageMode] = useState("none");
  const [characterColorDescription, setCharacterColorDescription] = useState("");
  const [referenceImages, setReferenceImages] = useState([]);
  const uniqueReferenceImageList = useMemo(() => uniqueReferenceImages(referenceImages), [referenceImages]);
  const [referenceUploading, setReferenceUploading] = useState(false);
  const [referenceDragActive, setReferenceDragActive] = useState(false);
  const [referenceLibraryOpen, setReferenceLibraryOpen] = useState(false);
  const [referenceLibraryImages, setReferenceLibraryImages] = useState([]);
  const [referenceLibraryLoading, setReferenceLibraryLoading] = useState(false);
  const [referenceLibrarySearch, setReferenceLibrarySearch] = useState("");
  const [referenceLibrarySelectedIds, setReferenceLibrarySelectedIds] = useState([]);
  const [referenceLibraryError, setReferenceLibraryError] = useState("");
  const [jobs, setJobs] = useState([]);
  const [flowJobs, setFlowJobs] = useState([]);
  const [imageHistoryPage, setImageHistoryPage] = useState(0);
  const [imageHistoryTotal, setImageHistoryTotal] = useState(0);
  const [imageHistoryActiveTotal, setImageHistoryActiveTotal] = useState(null);
  const [imageHistoryLegacy, setImageHistoryLegacy] = useState(false);
  const [providerAccounts, setProviderAccounts] = useState([]);
  const [providerAccountsLoading, setProviderAccountsLoading] = useState(false);
  const [providerAccountsLoaded, setProviderAccountsLoaded] = useState(false);
  const [providerAccountsError, setProviderAccountsError] = useState("");
  const [loadingFlowJobs, setLoadingFlowJobs] = useState(false);
  const [owners, setOwners] = useState([]);
  const [ownerFilter, setOwnerFilter] = useState("all");
  const [historyProviderFilter, setHistoryProviderFilter] = useState("all");
  const [historyStatusFilter, setHistoryStatusFilter] = useState("all");
  const [historySearch, setHistorySearch] = useState("");
  const [debouncedHistorySearch, setDebouncedHistorySearch] = useState("");
  useEffect(() => {
    const timer = window.setTimeout(() => {
      setDebouncedHistorySearch(historySearch.trim());
    }, 250);
    return () => window.clearTimeout(timer);
  }, [historySearch]);
  const [selection, setSelection] = useState({ mediaType, ids: [] });
  const [loadingJobs, setLoadingJobs] = useState(false);
  const [historyLoaded, setHistoryLoaded] = useState(false);
  const [historyLoadError, setHistoryLoadError] = useState("");
  const [deletingJobs, setDeletingJobs] = useState(false);
  const [deletingFailedJobs, setDeletingFailedJobs] = useState(false);
  const [deletingJobId, setDeletingJobId] = useState("");
  const [cancellingJobId, setCancellingJobId] = useState("");
  const [cancellingImageJobs, setCancellingImageJobs] = useState(false);
  const [deletingCancelledJobs, setDeletingCancelledJobs] = useState(false);
  const [bulkDeletingAllImages, setBulkDeletingAllImages] = useState(false);
  const [downloadingJobs, setDownloadingJobs] = useState(false);
  const [retryingJobId, setRetryingJobId] = useState("");
  const [recoveringFlowImageId, setRecoveringFlowImageId] = useState("");
  const [loadingSimilarJobId, setLoadingSimilarJobId] = useState("");
  const [jobInfo, setJobInfo] = useState(null);
  const [loadingJobInfoId, setLoadingJobInfoId] = useState("");
  const [submitting, setSubmitting] = useState(false);
  const [notice, setNotice] = useState("");
  const [error, setError] = useState("");
  const referenceFileInputRef = useRef(null);
  const referenceUploadLockRef = useRef(false);
  const deletedJobIdsRef = useRef(new Set());
  const retrySourceByTaskIdRef = useRef(new Map());
  const handledQueueActionRef = useRef("");
  const queueActionHandlersRef = useRef(null);
  const jobsRequestCoordinatorRef = useRef(createHistoryRequestCoordinator());

  const headers = useMemo(() => {
    const value = { ...maiVideoHeaders(), Accept: "application/json" };
    if (adminKey.trim()) value["X-Gateway-Admin-Key"] = adminKey.trim();
    return value;
  }, [adminKey]);

  const readJson = useCallback(async (response) => {
    const raw = await response.text();
    let payload = {};
    try {
      payload = raw ? JSON.parse(raw) : {};
    } catch {
      payload = { error: raw.slice(0, 300) };
    }
    if (!response.ok) throw new Error(payload.error || payload.detail || "Gateway từ chối thao tác Muse");
    return payload;
  }, []);

  const loadJobs = useCallback(async ({ quiet = false } = {}) => {
    const coordinator = jobsRequestCoordinatorRef.current;
    const requestId = coordinator.begin(quiet);
    if (requestId === null) return;
    if (!quiet) setLoadingJobs(true);
    try {
      if (!historyOnly && mediaType === "image") {
        const params = new URLSearchParams({ limit: String(IMAGE_HISTORY_PAGE_SIZE), offset: String(imageHistoryPage * IMAGE_HISTORY_PAGE_SIZE) });
        if (isAdmin && ownerFilter !== "all") params.set("owner_id", ownerFilter);
        if (historyProviderFilter !== "all") params.set("provider", historyProviderFilter);
        if (historyStatusFilter !== "all") params.set("status", historyStatusFilter);
        if (debouncedHistorySearch) params.set("search", debouncedHistorySearch);
        const response = await fetch(`/api/image-history?${params}`, { cache: "no-store", headers, signal: AbortSignal.timeout(45000) });
        const payload = await readJson(response);
        if (!coordinator.isCurrent(requestId)) return;
        setHistoryLoaded(true);
        setHistoryLoadError("");
        const items = Array.isArray(payload.items) ? payload.items : [];
        setJobs(items.filter((item) => item.source === "muse" && item.job && !deletedJobIdsRef.current.has(String(item.job.id))).map((item) => item.job));
        setFlowJobs(items.filter((item) => item.source === "flow" && item.job && !deletedJobIdsRef.current.has(String(item.job.id))).map((item) => item.job));
        const total = Math.max(0, Number(payload.total) || 0);
        setImageHistoryTotal(total);
        const activeTotalRaw = payload.active_total;
        setImageHistoryActiveTotal(
          activeTotalRaw !== undefined && activeTotalRaw !== null && Number.isFinite(Number(activeTotalRaw))
            ? Math.max(0, Number(activeTotalRaw))
            : null,
        );
        setImageHistoryLegacy(Boolean(payload.legacy));
        setOwners(Array.isArray(payload.owners) ? payload.owners : []);
        const lastPage = Math.max(0, Math.ceil(total / IMAGE_HISTORY_PAGE_SIZE) - 1);
        if (imageHistoryPage > lastPage) setImageHistoryPage(lastPage);
        return;
      }
      const params = new URLSearchParams({ limit: "200", media_type: mediaType });
      if (historyOnly) {
        params.set("include_owners", "1");
        if (targetOwnerId) params.set("owner_id", targetOwnerId);
        else if (ownerFilter !== "all") params.set("owner_id", ownerFilter);
      }
      const response = await fetch(`/api/muse/jobs?${params.toString()}`, { cache: "no-store", headers, signal: AbortSignal.timeout(45000) });
      const payload = await readJson(response);
      if (!coordinator.isCurrent(requestId)) return;
      setHistoryLoaded(true);
      setHistoryLoadError("");
      setJobs((current) => mergeMuseJobSnapshot(
        current,
        payload.jobs,
        retrySourceByTaskIdRef.current,
        deletedJobIdsRef.current,
      ));
      if (historyOnly) setOwners(Array.isArray(payload.owners) ? payload.owners : []);
    } catch (loadError) {
      if (coordinator.isCurrent(requestId)) {
        const message = loadError?.name === "TimeoutError" || loadError?.name === "AbortError"
          ? "Quá thời gian tải lịch sử. Vui lòng thử lại."
          : loadError?.message || "Không tải được hàng đợi Muse.";
        setHistoryLoadError(message);
        if (!quiet) setError(message);
      }
    } finally {
      coordinator.finish();
      if (coordinator.isCurrent(requestId)) setLoadingJobs(false);
    }
  }, [debouncedHistorySearch, headers, historyOnly, historyProviderFilter, historyStatusFilter, imageHistoryPage, isAdmin, mediaType, ownerFilter, readJson, targetOwnerId]);

  const loadFlowJobs = useCallback(async ({ quiet = false } = {}) => {
    if (!quiet) setLoadingFlowJobs(true);
    try {
      await loadJobs({ quiet });
    } finally {
      setLoadingFlowJobs(false);
    }
  }, [loadJobs]);

  const loadProviderAccounts = useCallback(async ({ quiet = false } = {}) => {
    if (!quiet) setProviderAccountsLoading(true);
    try {
      const response = await fetch("/api/accounts", { cache: "no-store", headers });
      const payload = await readJson(response);
      setProviderAccounts(Array.isArray(payload.accounts) ? payload.accounts : []);
      setProviderAccountsError("");
    } catch (loadError) {
      setProviderAccountsError(loadError?.message || "Không kiểm tra được trạng thái tài khoản tạo ảnh.");
    } finally {
      setProviderAccountsLoaded(true);
      if (!quiet) setProviderAccountsLoading(false);
    }
  }, [headers, readJson]);

  useEffect(() => {
    try {
      const saved = JSON.parse(window.sessionStorage.getItem("dola-muse-retry-order-v1") || "[]");
      if (Array.isArray(saved)) {
        for (const [retryId, sourceId] of saved.slice(-400)) {
          if (retryId && sourceId) {
            retrySourceByTaskIdRef.current.set(String(retryId), String(sourceId));
          }
        }
      }
    } catch { /* Ignore a malformed local retry-order snapshot. */ }
  }, []);

  useEffect(() => {
    const timer = window.setTimeout(() => {
      void loadJobs();
    }, 0);
    return () => window.clearTimeout(timer);
  }, [loadJobs]);

  useEffect(() => {
    const timer = window.setInterval(() => void loadJobs({ quiet: true }), 5000);
    return () => window.clearInterval(timer);
  }, [loadJobs]);

  useEffect(() => {
    if (historyOnly) return undefined;
    const initial = window.setTimeout(() => void loadProviderAccounts(), 0);
    const timer = window.setInterval(() => void loadProviderAccounts({ quiet: true }), 30000);
    return () => {
      window.clearTimeout(initial);
      window.clearInterval(timer);
    };
  }, [historyOnly, loadProviderAccounts]);

  useEffect(() => {
    if (historyOnly || mediaType !== "video") return undefined;
    const timer = window.setTimeout(() => {
      try {
        const rawDetails = window.sessionStorage.getItem("dola-muse-similar-details");
        if (!rawDetails) return;
        window.sessionStorage.removeItem("dola-muse-similar-details");
        const details = JSON.parse(rawDetails);
        if (details?.media_type !== "video") return;
        const references = Array.isArray(details.reference_images) ? details.reference_images : [];
        const names = Array.isArray(details.reference_image_names) ? details.reference_image_names : [];
        setPromptDrafts((current) => ({ ...current, video: String(details.prompt || "") }));
        setRatio(RATIOS.includes(details.ratio) ? details.ratio : "9:16");
        const savedDuration = Number(details.duration);
        const hasSupportedDuration = DURATIONS.includes(savedDuration);
        setDuration(hasSupportedDuration ? savedDuration : 10);
        setReferenceImageMode(details.reference_image_mode === "sketch" ? "none" : details.reference_image_mode || "none");
        setCharacterColorDescription(String(details.character_color_description || ""));
        setReferenceImages(references.map((url, index) => ({
          url: String(url || ""),
          name: String(names[index] || `Ảnh tham chiếu ${index + 1}`),
          previewUrl: "",
        })).filter((item) => item.url));
        setNotice(hasSupportedDuration
          ? "Đã nạp prompt và cấu hình vào form. Bạn có thể chỉnh sửa trước khi tạo."
          : "Đã nạp prompt. Thời lượng cũ không còn hỗ trợ; form đang chọn 10s, bạn có thể đổi sang 5s.");
      } catch {
        window.sessionStorage.removeItem("dola-muse-similar-details");
        setError("Không thể nạp tác vụ Muse để tạo tương tự.");
      }
    }, 0);
    return () => window.clearTimeout(timer);
  }, [historyOnly, mediaType]);

  useEffect(() => {
    if (!referenceLibraryOpen) return undefined;
    const closeOnEscape = (event) => {
      if (event.key === "Escape") setReferenceLibraryOpen(false);
    };
    window.addEventListener("keydown", closeOnEscape);
    return () => window.removeEventListener("keydown", closeOnEscape);
  }, [referenceLibraryOpen]);

  useEffect(() => {
    if (!jobInfo) return undefined;
    const closeOnEscape = (event) => {
      if (event.key === "Escape") setJobInfo(null);
    };
    window.addEventListener("keydown", closeOnEscape);
    return () => window.removeEventListener("keydown", closeOnEscape);
  }, [jobInfo]);

  const promptText = promptDrafts[mediaType] || "";
  const prompt = promptText.trim();
  const isFlowImage = mediaType === "image" && imageProvider === "flow";
  const flowPrompts = useMemo(() => splitFlowPrompts(promptText), [promptText]);
  const activePromptCount = isFlowImage ? flowPrompts.length : (prompt ? 1 : 0);
  const activePromptLimit = MAX_MUSE_PROMPT_CHARS;
  const museAccounts = providerAccounts.filter((account) => (
    account?.muse_enabled !== false && account?.muse_login_ok !== false
  ));
  const museAccountCount = museAccounts.filter((account) => (
    mediaType !== "video" || account.muse_video_enabled !== false
  )).length;
  const nextVideoReset = Math.min(...providerAccounts
    .map((account) => Number(account.muse_video_cooldown_until))
    .filter((until) => until > 0));
  const flowEnabledAccountCount = providerAccounts.filter((account) => account?.flow_enabled === true).length;
  const flowAccountCount = providerAccounts.filter((account) => (
    account?.flow_enabled === true && account?.flow_login_ok === true && account?.flow_image_enabled !== false
  )).length;
  const selectedProviderLabel = isFlowImage ? "Google Flow" : "Muse.ai";
  const selectedProviderAccountCount = isFlowImage ? flowAccountCount : museAccountCount;
  const accountReadinessMessage = providerAccountsLoading || !providerAccountsLoaded
    ? ""
    : providerAccountsError
      ? `Không kiểm tra được tài khoản ${selectedProviderLabel}. ${providerAccountsError}`
      : selectedProviderAccountCount === 0 && isFlowImage && flowEnabledAccountCount > 0
        ? `${flowEnabledAccountCount} profile đã bật Flow nhưng chưa xác minh đăng nhập. Mở profile, đăng nhập Google Flow rồi đóng profile để Gateway kiểm tra session.`
        : mediaType === "video" && !museAccountCount && Number.isFinite(nextVideoReset)
          ? `Muse đã hết lượt video. Dự kiến có tài khoản dùng lại từ ${new Date(nextVideoReset * 1000).toLocaleString("vi-VN")}.`
        : selectedProviderAccountCount === 0
          ? `Tài khoản ${selectedProviderLabel} đang lỗi hoặc chưa bật điều phối. Hãy kiểm tra profile trong Tài khoản Muse và Flow.`
        : "";
  const accountReadinessBlocked = providerAccountsLoading
    || !providerAccountsLoaded
    || Boolean(providerAccountsError)
    || selectedProviderAccountCount === 0;
  const invalidFlowPrompt = isFlowImage && (
    !flowPrompts.length
    || flowPrompts.length > 1
    || flowPrompts.some((item) => item.length > MAX_MUSE_PROMPT_CHARS)
  );
  const activeFlowCount = flowJobs.filter((job) => ACTIVE_STATUSES.has(job.status)).length;
  const filteredReferenceLibraryImages = useMemo(() => {
    const query = referenceLibrarySearch.trim().toLowerCase();
    if (!query) return referenceLibraryImages;
    return referenceLibraryImages.filter((item) => mediaLibraryItemName(item).toLowerCase().includes(query));
  }, [referenceLibraryImages, referenceLibrarySearch]);
  const mediaJobs = jobs.filter((job) => job.media_type === mediaType && (!targetJobId || String(job.id) === String(targetJobId)));
  const singleJobView = historyOnly && Boolean(targetJobId);
  const activeMediaCount = mediaJobs.filter((job) => ACTIVE_STATUSES.has(job.status)).length;
  const selectedJobIds = selection.mediaType === mediaType ? selection.ids : [];
  // API snapshots arrive newest-first. Keep the established client order so a
  // retry or a status poll cannot move existing cards around the grid.
  const orderedJobs = mediaJobs;
  const historyItems = mediaType === "image" && !historyOnly
    ? [
      ...orderedJobs.map((job) => ({ source: "muse", job })),
      ...flowJobs.map((job) => ({ source: "flow", job })),
    ].sort((left, right) => createdAtSortValue(right.job.created_at) - createdAtSortValue(left.job.created_at))
    : orderedJobs.map((job) => ({ source: "muse", job }));
  const imageHistoryFiltersEnabled = !historyOnly && mediaType === "image";
  const normalizedHistorySearch = historySearch.trim().toLowerCase();
  const visibleHistoryItems = historyItems.filter(({ source, job }) => {
    if (!imageHistoryFiltersEnabled) return true;
    if (historyProviderFilter !== "all" && source !== historyProviderFilter) return false;
    if (historyStatusFilter === "active" && !ACTIVE_STATUSES.has(job.status)) return false;
    if (historyStatusFilter !== "all" && historyStatusFilter !== "active" && job.status !== historyStatusFilter) return false;
    if (!normalizedHistorySearch) return true;
    const searchable = [job.prompt, job.account_email, job.owner_email, job.model, job.ratio].map((value) => String(value || "").toLowerCase()).join(" ");
    return searchable.includes(normalizedHistorySearch);
  });
  const visibleMuseJobs = visibleHistoryItems.filter((item) => item.source === "muse").map((item) => item.job);
  const visibleFlowJobs = visibleHistoryItems.filter((item) => item.source === "flow").map((item) => item.job);
  const visibleActiveCount = visibleHistoryItems.filter(({ job }) => ACTIVE_STATUSES.has(job.status)).length;
  const imageHistoryFiltersActive = imageHistoryFiltersEnabled && (
    historyProviderFilter !== "all"
    || historyStatusFilter !== "all"
    || Boolean(normalizedHistorySearch)
    || ownerFilter !== "all"
  );
  const deletableJobs = visibleMuseJobs.filter((job) => job.status === "completed" && Boolean(job.result_url));
  const deletableFlowJobs = mediaType === "image" && !historyOnly
    ? visibleFlowJobs.filter((job) => job.status === "completed" && Boolean(job.result_url))
    : [];
  const deletableIds = [...new Set([
    ...deletableJobs.map((job) => String(job.id)),
    ...deletableFlowJobs.map((job) => String(job.id)),
  ])];
  const failedMuseJobs = visibleMuseJobs.filter((job) => job.status === "failed");
  const failedFlowJobs = visibleFlowJobs.filter((job) => job.status === "failed");
  const failedIds = [...failedMuseJobs, ...failedFlowJobs].map((job) => String(job.id));
  const selectedDeletableIds = selectedJobIds.filter((id) => deletableIds.includes(id));
  const cancelledMuseIds = visibleMuseJobs.filter((job) => job.status === "cancelled").map((job) => String(job.id));
  const cancelledFlowIds = visibleFlowJobs.filter((job) => job.status === "cancelled").map((job) => String(job.id));
  const cancelledIds = [...cancelledMuseIds, ...cancelledFlowIds];
  const selectedCancelledIds = selectedJobIds.filter((id) => cancelledIds.includes(id));
  const allCancelledSelected = cancelledIds.length > 0 && cancelledIds.every((id) => selectedJobIds.includes(id));
  const allDeletableSelected = deletableIds.length > 0
    && deletableIds.every((id) => selectedJobIds.includes(id));
  const historyActionsBusy = deletingJobs || deletingFailedJobs || Boolean(deletingJobId)
    || downloadingJobs || Boolean(retryingJobId) || Boolean(recoveringFlowImageId) || Boolean(loadingSimilarJobId)
    || Boolean(cancellingJobId) || cancellingImageJobs || deletingCancelledJobs || bulkDeletingAllImages;
  const bulkDeletableTotal = !historyOnly && mediaType === "image"
    ? (historyStatusFilter === "active"
      ? 0
      : historyStatusFilter !== "all"
        ? Math.max(0, Number(imageHistoryTotal) || 0)
        : Math.max(0, (Number(imageHistoryTotal) || 0) - (Number(imageHistoryActiveTotal ?? visibleActiveCount) || 0)))
    : 0;

  async function bulkDeleteAllImages() {
    if (historyOnly || mediaType !== "image" || historyActionsBusy || bulkDeletableTotal <= 0) return;
    const scopeText = imageHistoryFiltersActive
      ? `${bulkDeletableTotal} ảnh đã kết thúc khớp bộ lọc hiện tại (trên tất cả các trang)`
      : `TOÀN BỘ ${bulkDeletableTotal} ảnh đã kết thúc trên tất cả các trang`;
    if (!window.confirm(
      `Xoá vĩnh viễn ${scopeText}?\n\nCác job đang chờ/đang chạy, video và job chưa quyết toán credit sẽ được giữ nguyên. Tệp ảnh kết quả trên Gateway cũng sẽ bị xoá.`
    )) return;
    setBulkDeletingAllImages(true);
    setError("");
    setNotice("Đang xoá hàng loạt ảnh...");
    try {
      const response = await fetch("/api/image-history/bulk-delete", {
        method: "POST",
        cache: "no-store",
        headers: { ...headers, "Content-Type": "application/json" },
        body: JSON.stringify({
          provider: historyProviderFilter,
          status: historyStatusFilter === "active" ? "all" : historyStatusFilter,
          search: debouncedHistorySearch,
          owner_id: isAdmin ? ownerFilter : "all",
        }),
        signal: AbortSignal.timeout(125000),
      });
      const payload = await readJson(response);
      const totalDeleted = Number(payload.total_deleted || 0);
      const filesDeleted = Number(payload.files_deleted || 0);
      const fileErrors = Number(payload.file_errors || 0);
      setSelection({ mediaType: "image", ids: [] });
      setImageHistoryPage(0);
      setNotice(
        `Đã xoá hàng loạt ${totalDeleted} ảnh${filesDeleted ? ` và ${filesDeleted} tệp kết quả` : ""}.`
        + (fileErrors ? ` (${fileErrors} tệp không xoá được)` : "")
      );
      void loadJobs({ quiet: true });
    } catch (bulkError) {
      setNotice("");
      setError(bulkError?.message || "Không thể xoá hàng loạt ảnh.");
      void loadJobs({ quiet: true });
    } finally {
      setBulkDeletingAllImages(false);
    }
  }

  async function deleteSelectedCancelledImages() {
    if (!selectedCancelledIds.length || historyActionsBusy) return;
    if (!window.confirm(`Xoá ${selectedCancelledIds.length} job ảnh đã dừng được chọn khỏi lịch sử? Ảnh tham chiếu của các job này cũng sẽ được xoá.`)) return;
    const selected = new Set(selectedCancelledIds);
    setDeletingCancelledJobs(true);
    setError("");
    try {
      const response = await fetch("/api/image-history/delete-cancelled", {
        method: "POST", cache: "no-store", headers: { ...headers, "Content-Type": "application/json" },
        body: JSON.stringify({ muse_ids: cancelledMuseIds.filter((id) => selected.has(id)), flow_ids: cancelledFlowIds.filter((id) => selected.has(id)) }),
        signal: AbortSignal.timeout(35000),
      });
      const payload = await readJson(response);
      const muse = new Set(payload.deleted_muse || []);
      const flow = new Set(payload.deleted_flow || []);
      muse.forEach((id) => deletedJobIdsRef.current.add(String(id)));
      setJobs((current) => current.filter((job) => !muse.has(String(job.id))));
      setFlowJobs((current) => current.filter((job) => !flow.has(String(job.id))));
      setSelection((current) => ({ ...current, ids: current.ids.filter((id) => !muse.has(id) && !flow.has(id)) }));
      setNotice(`Đã xoá ${muse.size + flow.size}/${selected.size} job đã dừng.`);
      void loadJobs({ quiet: true });
    } catch (deleteError) {
      setError(deleteError?.message || "Không thể xoá job đã dừng.");
    } finally {
      setDeletingCancelledJobs(false);
    }
  }

  async function cancelImageJobsOnPage() {
    if (!isAdmin || mediaType !== "image" || historyOnly || historyActionsBusy) return;
    const museIds = visibleMuseJobs.filter((job) => ACTIVE_STATUSES.has(job.status)).map((job) => String(job.id));
    const flowIds = visibleFlowJobs.filter((job) => ACTIVE_STATUSES.has(job.status)).map((job) => String(job.id));
    const count = museIds.length + flowIds.length;
    if (!count || !window.confirm(`Dừng ${count} job ảnh đang chờ hoặc đang chạy trên trang hiện tại? Lịch sử được giữ lại. Muse hoặc Flow có thể tiếp tục xử lý các yêu cầu đã nhận.`)) return;
    setCancellingImageJobs(true);
    setError("");
    setNotice("Đang dừng các job ảnh trên trang...");
    try {
      const response = await fetch("/api/image-history/cancel", {
        method: "POST", cache: "no-store", headers: { ...headers, "Content-Type": "application/json" },
        body: JSON.stringify({ muse_ids: museIds, flow_ids: flowIds }), signal: AbortSignal.timeout(65000),
      });
      const payload = await readJson(response);
      const muse = new Set(payload.cancelled_muse || []);
      const flow = new Set(payload.cancelled_flow || []);
      setJobs((current) => current.map((job) => muse.has(String(job.id)) ? { ...job, status: "cancelled" } : job));
      setFlowJobs((current) => current.map((job) => flow.has(String(job.id)) ? { ...job, status: "cancelled" } : job));
      setNotice(`Đã dừng ${muse.size + flow.size} job ảnh.${payload.skipped ? ` ${payload.skipped} job đã đổi trạng thái hoặc không còn chạy.` : ""}`);
      void loadJobs({ quiet: true });
    } catch (cancelError) {
      setNotice("");
      setError(cancelError?.message || "Không thể dừng hàng loạt job ảnh.");
      void loadJobs({ quiet: true });
    } finally {
      setCancellingImageJobs(false);
    }
  }

  function toggleMuseJobSelection(id) {
    setSelection((current) => {
      const ids = current.mediaType === mediaType ? current.ids : [];
      return {
        mediaType,
        ids: ids.includes(id)
          ? ids.filter((item) => item !== id)
          : [...ids, id],
      };
    });
  }

  function toggleAllMuseJobs() {
    if (!deletableIds.length || historyActionsBusy) return;
    setSelection({ mediaType, ids: allDeletableSelected ? [] : deletableIds });
  }

  async function deleteMuseJob(job) {
    const id = String(job?.id || "");
    const isFailed = job?.status === "failed";
    if (!id || historyActionsBusy || (!isFailed && job?.status !== "completed")) return;
    const mediaLabel = job.media_type === "video" ? "video" : "ảnh";
    const confirmation = isFailed
      ? `Xoá job ${mediaLabel} Muse bị lỗi này khỏi lịch sử?`
      : `Xoá ${mediaLabel} Muse này khỏi lịch sử và xoá tệp kết quả trên Gateway?`;
    if (!window.confirm(confirmation)) return;

    setDeletingJobId(id);
    setNotice(isFailed ? "Đang xoá job Muse bị lỗi..." : `Đang xoá ${mediaLabel} Muse...`);
    setError("");
    try {
      const response = await fetch("/api/muse/jobs/bulk-delete", {
        method: "POST",
        cache: "no-store",
        headers: { ...headers, "Content-Type": "application/json" },
        body: JSON.stringify({ media_type: job.media_type, task_ids: [id] }),
        signal: AbortSignal.timeout(30000),
      });
      const payload = await readJson(response);
      const deletedIds = new Set((Array.isArray(payload.deleted) ? payload.deleted : []).map(String));
      if (!deletedIds.has(id)) {
        const issues = [...(Array.isArray(payload.skipped) ? payload.skipped : []), ...(Array.isArray(payload.file_errors) ? payload.file_errors : [])];
        const issue = issues.find((item) => String(item.id) === id)?.error;
        throw new Error(issue || `Không thể xoá ${mediaLabel} Muse này.`);
      }

      deletedJobIdsRef.current.add(id);
      setJobs((current) => current.filter((item) => String(item.id) !== id));
      setSelection((current) => current.mediaType === job.media_type
        ? { ...current, ids: current.ids.filter((item) => item !== id) }
        : current);
      const fileDeleted = Array.isArray(payload.file_deleted) && payload.file_deleted.map(String).includes(id);
      setNotice(isFailed
        ? `Đã xoá job ${mediaLabel} Muse bị lỗi khỏi lịch sử.`
        : `Đã xoá ${mediaLabel} Muse khỏi lịch sử${fileDeleted ? " và tệp kết quả" : ""}.`);
    } catch (deleteError) {
      setNotice("");
      setError(deleteError?.message || `Không thể xoá ${mediaLabel} Muse này.`);
    } finally {
      setDeletingJobId("");
    }
  }

  async function cancelMuseJob(job) {
    const id = String(job?.id || "");
    if (!id || !ACTIVE_STATUSES.has(job?.status) || historyActionsBusy) return;
    if (!window.confirm(
      "Dừng tác vụ Muse này và giữ lại lịch sử? Nếu prompt đã được Muse nhận, Muse có thể vẫn tiếp tục xử lý ở phía dịch vụ."
    )) return;

    setCancellingJobId(id);
    setNotice("Đang dừng tác vụ Muse...");
    setError("");
    try {
      const response = await fetch(`/api/muse/jobs/${encodeURIComponent(id)}/cancel`, {
        method: "POST",
        cache: "no-store",
        headers,
        signal: AbortSignal.timeout(25000),
      });
      const payload = await readJson(response);
      setJobs((current) => current.map((item) => String(item.id) === id
        ? { ...item, ...payload, status: "cancelled" }
        : item));
      setSelection((current) => current.mediaType === job.media_type
        ? { ...current, ids: current.ids.filter((selectedId) => selectedId !== id) }
        : current);
      setJobInfo((current) => current && String(current.id) === id ? null : current);
      setNotice("Đã dừng tác vụ trên Gateway. Job vẫn được giữ trong lịch sử; Muse có thể tiếp tục xử lý nếu đã nhận prompt.");
    } catch (cancelError) {
      setNotice("");
      setError(cancelError?.message || "Không thể dừng tác vụ Muse.");
    } finally {
      setCancellingJobId("");
    }
  }

  async function getFlowImageJobDetails(id) {
    const response = await fetch(`/api/flow/images/jobs/${encodeURIComponent(id)}/details`, {
      cache: "no-store",
      headers,
      signal: AbortSignal.timeout(15000),
    });
    return readJson(response);
  }

  async function recoverFlowImagePreview(job) {
    const id = String(job?.id || "");
    if (!id || historyActionsBusy) return;
    setRecoveringFlowImageId(id);
    setError("");
    setNotice("Đang khôi phục ảnh từ project Google Flow...");
    try {
      const response = await fetch(`/api/flow/images/jobs/${encodeURIComponent(id)}/recover-preview`, {
        method: "POST",
        cache: "no-store",
        headers,
        signal: AbortSignal.timeout(190000),
      });
      const payload = await readJson(response);
      const resultUrl = String(payload.result_url || payload.job?.result_url || "").trim();
      if (!resultUrl) throw new Error("Google Flow chưa trả về file ảnh đã khôi phục.");
      setFlowJobs((current) => current.map((item) => String(item.id) === id
        ? { ...item, result_url: resultUrl, error: "" }
        : item));
      setNotice(payload.recovered === false
        ? "File ảnh Flow đã có trên Gateway; preview được làm mới."
        : "Đã khôi phục ảnh Flow vào Gateway; preview đã sẵn sàng.");
    } catch (recoverError) {
      setNotice("");
      setError(recoverError?.message || "Không thể khôi phục preview ảnh Google Flow.");
    } finally {
      setRecoveringFlowImageId("");
    }
  }

  async function showFlowImageJobInfo(job) {
    const id = String(job?.id || "");
    if (!id) return;
    setJobInfo({ source: "flow", job, details: null, loading: true, error: "" });
    setLoadingJobInfoId(id);
    try {
      const details = await getFlowImageJobDetails(id);
      setJobInfo((current) => current?.job?.id === id
        ? { ...current, job: { ...current.job, ...details }, details, loading: false, error: "" }
        : current);
    } catch (infoError) {
      setJobInfo((current) => current?.job?.id === id
        ? { ...current, loading: false, error: infoError?.message || "Không tải được thông tin job Flow." }
        : current);
    } finally {
      setLoadingJobInfoId((current) => current === id ? "" : current);
    }
  }

  async function loadSimilarFlowImageJob(job) {
    const id = String(job?.id || "");
    if (!id || !job?.prompt || historyActionsBusy) return;
    if ((promptDrafts.image || "").trim() || uniqueReferenceImageList.length) {
      if (!window.confirm("Nạp job Flow này sẽ thay prompt và ảnh tham chiếu hiện có. Tiếp tục?")) return;
    }

    setLoadingSimilarJobId(id);
    setNotice("Đang nạp prompt và cấu hình Google Flow...");
    setError("");
    try {
      const details = await getFlowImageJobDetails(id);
      const references = Array.isArray(details.reference_images) ? details.reference_images : [];
      const names = Array.isArray(details.reference_image_names) ? details.reference_image_names : [];
      const nextReferences = references.map((url, index) => ({
        url: String(url || ""),
        name: String(names[index] || `Ảnh tham chiếu ${index + 1}`),
        previewUrl: "",
      })).filter((item) => item.url);
      setImageProvider("flow");
      setFlowModel(FLOW_IMAGE_MODELS.some((model) => model.value === details.model) ? details.model : FLOW_IMAGE_MODELS[0].value);
      setPromptDrafts((current) => ({ ...current, image: String(details.prompt || job.prompt || "") }));
      setRatio(RATIOS.includes(details.ratio) ? details.ratio : "16:9");
      setReferenceImages(uniqueReferenceImages(nextReferences));
      setNotice(`Đã nạp prompt và ${nextReferences.length} ảnh tham chiếu Flow vào form.`);
      window.requestAnimationFrame(() => {
        const promptField = document.getElementById("muse-prompt");
        promptField?.scrollIntoView({ behavior: "smooth", block: "center" });
        promptField?.focus({ preventScroll: true });
      });
    } catch (similarError) {
      setNotice("");
      setError(similarError?.message || "Không thể nạp tác vụ Flow để tạo tương tự.");
    } finally {
      setLoadingSimilarJobId("");
    }
  }

  async function retryFlowImageJob(job) {
    const id = String(job?.id || "");
    if (!id || !RECREATABLE_STATUSES.has(job?.status) || !job?.prompt || historyActionsBusy) return;
    setRetryingJobId(id);
    setError("");
    setNotice("Đang gửi lại job Google Flow...");
    try {
      const details = await getFlowImageJobDetails(id);
      const response = await fetch("/api/flow/images/generations", {
        method: "POST",
        cache: "no-store",
        headers: { ...headers, "Content-Type": "application/json" },
        body: JSON.stringify({
          prompt: details.prompt || job.prompt,
          model: FLOW_IMAGE_MODELS.some((model) => model.value === details.model) ? details.model : FLOW_IMAGE_MODELS[0].value,
          ratio: RATIOS.includes(details.ratio) ? details.ratio : "16:9",
          reference_images: Array.isArray(details.reference_images) ? details.reference_images : [],
          reference_image_names: Array.isArray(details.reference_image_names) ? details.reference_image_names : [],
        }),
        signal: AbortSignal.timeout(75000),
      });
      const payload = await readJson(response);
      const accepted = Number(payload.summary?.accepted || payload.accepted || payload.jobs?.length || 0);
      if (!accepted) throw new Error(payload.error || "Google Flow chưa nhận job mới.");
      setNotice("Đã xếp job ảnh Google Flow mới.");
      setError("");
      if (imageHistoryPage !== 0) setImageHistoryPage(0);
      else await loadJobs({ quiet: true });
    } catch (retryError) {
      setNotice("");
      setError(retryError?.message || "Không thể tạo lại ảnh Google Flow.");
    } finally {
      setRetryingJobId("");
    }
  }

  async function deleteFlowImageJob(job) {
    const id = String(job?.id || "");
    const isFailed = job?.status === "failed";
    if (!id || historyActionsBusy || (!isFailed && !(job?.status === "completed" && job?.result_url))) return;
    const confirmation = isFailed
      ? "Xoá job ảnh Google Flow bị lỗi này khỏi lịch sử?"
      : "Xoá ảnh Google Flow này khỏi lịch sử và xoá tệp kết quả trên Gateway?";
    if (!window.confirm(confirmation)) return;

    setDeletingJobId(id);
    setNotice(isFailed ? "Đang xoá job Flow bị lỗi..." : "Đang xoá ảnh Flow...");
    setError("");
    try {
      const response = await fetch("/api/flow/images/jobs/bulk-delete", {
        method: "POST",
        cache: "no-store",
        headers: { ...headers, "Content-Type": "application/json" },
        body: JSON.stringify({ ids: [id] }),
        signal: AbortSignal.timeout(30000),
      });
      const payload = await readJson(response);
      const deletedIds = new Set((Array.isArray(payload.deleted) ? payload.deleted : []).map(String));
      deletedIds.forEach((deletedId) => deletedJobIdsRef.current.add(deletedId));
      setFlowJobs((current) => current.filter((item) => !deletedIds.has(String(item.id))));
      setSelection((current) => current.mediaType === "image"
        ? { ...current, ids: current.ids.filter((selectedId) => !deletedIds.has(selectedId)) }
        : current);
      setJobInfo((current) => current?.source === "flow" && deletedIds.has(String(current.job?.id)) ? null : current);
      const fileDeleted = Array.isArray(payload.file_deleted) && payload.file_deleted.map(String).includes(id);
      setNotice(isFailed
        ? `Đã xoá job Flow lỗi khỏi lịch sử.`
        : `Đã xoá ảnh Flow khỏi lịch sử${fileDeleted ? " và tệp kết quả" : ""}.`);
      const skipped = Array.isArray(payload.skipped) ? payload.skipped : [];
      if (skipped.length) setError(skipped[0].error || "Job Flow chưa thể xoá.");
      else if (!deletedIds.size) setError("Không có kết quả Flow nào được xoá.");
    } catch (deleteError) {
      setNotice("");
      setError(deleteError?.message || "Không thể xoá ảnh Google Flow.");
    } finally {
      setDeletingJobId("");
    }
  }

  async function cancelFlowImageJob(job) {
    const id = String(job?.id || "");
    if (!isAdmin || !id || !ACTIVE_STATUSES.has(job?.status) || historyActionsBusy) return;
    if (!window.confirm("Dừng job Google Flow này? Job sẽ vẫn được lưu trong lịch sử.")) return;

    setCancellingJobId(id);
    setNotice("Đang dừng job Google Flow...");
    setError("");
    try {
      const response = await fetch("/api/image-history/cancel", {
        method: "POST",
        cache: "no-store",
        headers: { ...headers, "Content-Type": "application/json" },
        body: JSON.stringify({ muse_ids: [], flow_ids: [id] }),
        signal: AbortSignal.timeout(30000),
      });
      const payload = await readJson(response);
      const cancelledIds = new Set((payload.cancelled_flow || []).map(String));
      setFlowJobs((current) => current.map((item) => cancelledIds.has(String(item.id)) ? { ...item, status: "cancelled" } : item));
      setNotice(cancelledIds.has(id) ? "Đã dừng job Google Flow." : "Job đã đổi trạng thái hoặc không còn chạy.");
      void loadJobs({ quiet: true });
    } catch (cancelError) {
      setNotice("");
      setError(cancelError?.message || "Không thể dừng job Google Flow.");
    } finally {
      setCancellingJobId("");
    }
  }

  async function deleteFailedMuseJobs() {
    const ids = failedIds;
    if (!ids.length || historyActionsBusy) return;
    const mediaLabel = mediaType === "image" ? "ảnh" : "video";
    if (!window.confirm(`Xoá ${ids.length} job ${mediaLabel} Muse/Flow bị lỗi khỏi lịch sử?`)) return;

    setDeletingFailedJobs(true);
    setNotice(`Đang xoá ${ids.length} job ${mediaLabel} bị lỗi...`);
    setError("");
    try {
      const requests = [];
      if (failedMuseJobs.length) requests.push({
        promise: fetch("/api/muse/jobs/bulk-delete", {
          method: "POST",
          cache: "no-store",
          headers: { ...headers, "Content-Type": "application/json" },
          body: JSON.stringify({ media_type: mediaType, task_ids: failedMuseJobs.map((job) => String(job.id)) }),
          signal: AbortSignal.timeout(30000),
        }).then(readJson),
      });
      if (failedFlowJobs.length) requests.push({
        promise: fetch("/api/flow/images/jobs/bulk-delete", {
          method: "POST",
          cache: "no-store",
          headers: { ...headers, "Content-Type": "application/json" },
          body: JSON.stringify({ ids: failedFlowJobs.map((job) => String(job.id)) }),
          signal: AbortSignal.timeout(30000),
        }).then(readJson),
      });
      const results = await Promise.all(requests.map(async ({ promise }) => {
        try { return { payload: await promise }; }
        catch (requestError) { return { error: requestError?.message || "Không thể xoá job." }; }
      }));
      const deletedIds = new Set(results.flatMap(({ payload }) => Array.isArray(payload?.deleted) ? payload.deleted.map(String) : []));
      deletedIds.forEach((id) => deletedJobIdsRef.current.add(id));
      setJobs((current) => current.filter((job) => !deletedIds.has(String(job.id))));
      setFlowJobs((current) => current.filter((job) => !deletedIds.has(String(job.id))));
      setSelection((current) => current.mediaType === mediaType
        ? { ...current, ids: current.ids.filter((id) => !deletedIds.has(id)) }
        : current);
      setNotice(`Đã xoá ${deletedIds.size}/${ids.length} job lỗi khỏi lịch sử.`);
      const skipped = results.flatMap(({ payload }) => Array.isArray(payload?.skipped) ? payload.skipped : []);
      const failedRequests = results.filter((result) => result.error);
      if (skipped.length || failedRequests.length) {
        const details = [...skipped, ...failedRequests.map((result) => ({ error: result.error }))]
          .slice(0, 3).map((item) => item.error || "Không thể xoá job").join(" · ");
        setError(`Giữ lại ${skipped.length + failedRequests.length} job chưa thể xoá${details ? `: ${details}` : ""}.`);
      } else if (!deletedIds.size) {
        setError("Không có job lỗi nào được xoá.");
      }
    } catch (deleteError) {
      setNotice("");
      setError(deleteError?.message || "Không thể xoá các job ảnh bị lỗi.");
    } finally {
      setDeletingFailedJobs(false);
    }
  }

  async function retryMuseJob(job) {
    const id = String(job?.id || "");
    const replaceFailedSource = job?.status === "failed";
    if (!id || !RECREATABLE_STATUSES.has(job?.status) || !job?.prompt || historyActionsBusy) return;
    if (job?.failure_code === "MUSE_RENDER_PENDING_NO_THREAD") {
      const mediaLabel = job.media_type === "video" ? "video" : "ảnh";
      setError(`Muse có thể đã nhận prompt nhưng Dola chưa lưu được URL hội thoại. Hãy kiểm tra profile Muse trước khi gửi lại để tránh tạo ${mediaLabel} trùng.`);
      return;
    }
    if (!canRetryMuseJob(job)) {
      setError("Thời lượng cũ không còn hỗ trợ. Dùng ‘Tạo tương tự’ để chọn 5s, 10s hoặc 15s.");
      return;
    }
    const mediaLabel = job.media_type === "video" ? "video" : "ảnh";
    setRetryingJobId(id);
    try {
      const response = await fetch(`/api/muse/jobs/${encodeURIComponent(id)}/retry`, {
        method: "POST",
        cache: "no-store",
        headers,
        signal: AbortSignal.timeout(30000),
      });
      const payload = await readJson(response);
      if (!payload?.id || payload.status === "failed") {
        throw new Error(payload?.error || "Gateway chưa nhận được tác vụ tạo lại.");
      }
      const retryId = String(payload.id);
      if (retryId !== id && replaceFailedSource) {
        retrySourceByTaskIdRef.current.set(retryId, id);
        while (retrySourceByTaskIdRef.current.size > 400) {
          const oldest = retrySourceByTaskIdRef.current.keys().next().value;
          retrySourceByTaskIdRef.current.delete(oldest);
        }
        try {
          window.sessionStorage.setItem(
            "dola-muse-retry-order-v1",
            JSON.stringify([...retrySourceByTaskIdRef.current.entries()]),
          );
        } catch { /* Keep the in-memory stable order if storage is unavailable. */ }
      }
      const retryJob = {
        ...job,
        ...payload,
        id: retryId,
        status: payload.status || "queued",
        error: payload.error || null,
      };
      setJobs((current) => {
        const sourceIndex = current.findIndex((item) => String(item?.id || "") === id);
        const next = replaceFailedSource
          ? current.filter((item) => String(item?.id || "") !== id)
          : [...current];
        if (sourceIndex < 0) return [retryJob, ...next];
        next.splice(Math.min(sourceIndex, next.length), 0, retryJob);
        return next;
      });
      setNotice(`Đã xếp job ${mediaLabel} Muse mới từ cấu hình đã lưu.`);
      setError("");
    } catch (retryError) {
      setError(retryError?.message || `Không thể tạo lại ${mediaLabel} Muse.`);
    } finally {
      setRetryingJobId("");
    }
  }

  async function loadSimilarMuseJob(job) {
    const id = String(job?.id || "");
    if (!id || !job?.prompt || historyActionsBusy) return;
    if (!historyOnly && ((promptDrafts[mediaType] || "").trim() || uniqueReferenceImageList.length)) {
      if (!window.confirm("Nạp tác vụ này sẽ thay prompt và ảnh tham chiếu hiện có. Tiếp tục?")) return;
    }

    setLoadingSimilarJobId(id);
    setNotice("Đang nạp prompt và cấu hình Muse...");
    setError("");
    try {
      const response = await fetch(`/api/muse/jobs/${encodeURIComponent(id)}/details`, {
        cache: "no-store",
        headers,
        signal: AbortSignal.timeout(15000),
      });
      const details = await readJson(response);
      if (details.media_type !== mediaType) {
        throw new Error("Tác vụ này thuộc trang tạo ảnh/video khác.");
      }

      if (historyOnly) {
        window.sessionStorage.setItem("dola-muse-similar-details", JSON.stringify(details));
        setNotice("");
        onCreateSimilar?.();
        return;
      }

      const references = Array.isArray(details.reference_images) ? details.reference_images : [];
      const names = Array.isArray(details.reference_image_names) ? details.reference_image_names : [];
      const nextReferences = references.map((url, index) => ({
        url: String(url || ""),
        name: String(names[index] || `Ảnh tham chiếu ${index + 1}`),
        previewUrl: "",
      })).filter((item) => item.url);
      setPromptDrafts((current) => ({ ...current, [mediaType]: String(details.prompt || "") }));
      setRatio(RATIOS.includes(details.ratio) ? details.ratio : "9:16");
      let hasSupportedDuration = true;
      if (mediaType === "video") {
        const savedDuration = Number(details.duration);
        hasSupportedDuration = DURATIONS.includes(savedDuration);
        setDuration(hasSupportedDuration ? savedDuration : 10);
        // Saved references for sketch-mode jobs are already the processed pencil images.
        setReferenceImageMode(details.reference_image_mode === "sketch" ? "none" : details.reference_image_mode || "none");
        setCharacterColorDescription(String(details.character_color_description || ""));
      }
      setReferenceImages(uniqueReferenceImages(nextReferences));
      setNotice(hasSupportedDuration
        ? "Đã nạp prompt và cấu hình vào form. Bạn có thể chỉnh sửa trước khi tạo."
        : "Đã nạp prompt. Thời lượng cũ không còn hỗ trợ; form đang chọn 10s, bạn có thể đổi sang 5s.");
      window.requestAnimationFrame(() => {
        const promptField = document.getElementById("muse-prompt");
        promptField?.scrollIntoView({ behavior: "smooth", block: "center" });
        promptField?.focus({ preventScroll: true });
      });
    } catch (similarError) {
      setNotice("");
      setError(similarError?.message || "Không thể nạp tác vụ Muse để tạo tương tự.");
    } finally {
      setLoadingSimilarJobId("");
    }
  }

  async function showMuseJobInfo(job) {
    const id = String(job?.id || "");
    if (!id) return;
    setJobInfo({ source: "muse", job, details: null, loading: true, error: "" });
    setLoadingJobInfoId(id);
    try {
      const response = await fetch(`/api/muse/jobs/${encodeURIComponent(id)}/details`, {
        cache: "no-store",
        headers,
        signal: AbortSignal.timeout(15000),
      });
      const details = await readJson(response);
      setJobInfo((current) => current?.job?.id === id
        ? { ...current, details, loading: false, error: "" }
        : current);
    } catch (infoError) {
      setJobInfo((current) => current?.job?.id === id
        ? { ...current, loading: false, error: infoError?.message || "Không tải được thông tin job Muse." }
        : current);
    } finally {
      setLoadingJobInfoId((current) => current === id ? "" : current);
    }
  }

  function renderMuseJobInfoModal() {
    if (!jobInfo || typeof document === "undefined") return null;
    const job = jobInfo.job || {};
    const details = jobInfo.details || {};
    const isFlowJob = jobInfo.source === "flow";
    const outputJob = { ...job, ...details };
    const references = Array.isArray(details.reference_images) ? details.reference_images : [];
    const referenceNames = Array.isArray(details.reference_image_names)
      ? details.reference_image_names
      : [];
    const uploadMatch = isFlowJob ? null : String(job.error || "").match(/\((\d+)\/(\d+) ảnh mới được nhận diện\)/i);
    const referenceStatus = uploadMatch
      ? `${uploadMatch[1]}/${uploadMatch[2]} được Muse nhận diện`
      : references.length
        ? `${references.length} ảnh đã lưu trong job`
        : Number(details.reference_count || job.reference_count || 0)
          ? `${Number(details.reference_count || job.reference_count)} ảnh đã lưu trong job`
          : "Không dùng ảnh tham chiếu";
    const mediaLabel = job.media_type === "video" ? "Video" : "Ảnh";
    const providerLabel = isFlowJob ? "Google Flow" : "Muse.ai";
    const imageResultPath = job.media_type === "image"
      ? isFlowJob ? getFlowImagePath(outputJob) : getMuseResultPath(outputJob)
      : "";
    const imageDownloadUrl = imageResultPath
      ? isFlowJob ? getFlowImageDownloadUrl(outputJob) : getMuseDownloadUrl(outputJob)
      : "";
    const imageFilename = isFlowJob ? getFlowImageFilename(outputJob) : getMuseResultFilename(outputJob);

    return createPortal(
      <div
        className="job-info-backdrop"
        role="presentation"
        onClick={(event) => {
          if (event.target === event.currentTarget) setJobInfo(null);
        }}
      >
        <section
          className="job-info-modal"
          role="dialog"
          aria-modal="true"
          aria-labelledby="muse-job-info-title"
          onClick={(event) => event.stopPropagation()}
        >
          <div className="job-info-header">
            <div className="job-info-heading-copy">
              <div className="panel-kicker">{providerLabel.toUpperCase()} · {mediaLabel.toUpperCase()}</div>
              <h3 id="muse-job-info-title">Thông tin job {providerLabel}</h3>
              <span title={job.id}>{job.id || "—"}</span>
            </div>
            <button
              type="button"
              className="icon-button job-info-close"
              onClick={() => setJobInfo(null)}
              aria-label={`Đóng thông tin job ${providerLabel}`}
            >
              <X size={16} />
            </button>
          </div>

          <div className="job-info-content">
            <div className="job-info-status-row">
              <span className={`muse-status muse-status-${job.status || "unknown"}`}>
                {mediaStatus(job.status)}
              </span>
              <span>{ACTIVE_STATUSES.has(job.status)
                ? "Đóng cửa sổ này không dừng job đang chạy."
                : job.error
                  ? "Job đã dừng; xem lỗi và ảnh tham chiếu bên dưới."
                  : `Thông tin được lưu từ Gateway ${providerLabel}.`}</span>
            </div>

            <div className="job-info-grid">
              <div><span>Profile {providerLabel}</span><strong>{job.account_email || "Đang phân profile"}</strong></div>
              {job.owner_email ? <div><span>Email người dùng</span><strong>{job.owner_email}</strong></div> : null}
              {job.media_type === "video" ? <div><span>Thời lượng</span><strong>{details.duration || job.duration ? `${details.duration || job.duration}s` : "—"}</strong></div> : null}
              {isFlowJob && details.model ? <div><span>Model</span><strong>{flowModelLabel(details.model)}</strong></div> : null}
              <div><span>Tỷ lệ khung hình</span><strong>{details.ratio || job.ratio || "—"}</strong></div>
              <div><span>Ảnh tham chiếu</span><strong>{referenceStatus}</strong></div>
              <div><span>Thời điểm tạo</span><strong>{formatCreatedAt(job.created_at) || "—"}</strong></div>
              {job.submission_state ? <div><span>Bước gửi</span><strong>{job.submission_state}</strong></div> : null}
              {(details.reference_image_mode || details.reference_mode) ? <div><span>Xử lý ảnh tham chiếu</span><strong>{details.reference_image_mode || details.reference_mode}</strong></div> : null}
            </div>

            {job.media_type === "image" && imageResultPath ? (
              <div className="job-info-block">
                <div className="panel-kicker">ẢNH ĐÃ TẠO</div>
                <div className="job-info-image-preview">
                  <Image
                    src={imageResultPath}
                    alt={`Ảnh ${providerLabel} đã tạo`}
                    width={1600}
                    height={1200}
                    unoptimized
                  />
                </div>
                {imageDownloadUrl ? (
                  <div className="job-info-output-actions">
                    <a className="job-info-output-link" href={imageDownloadUrl} download={imageFilename}>
                      <Download size={13} /> Tải ảnh
                    </a>
                  </div>
                ) : null}
              </div>
            ) : null}

            {job.media_type === "video" ? <MuseVideoOutput job={job} savedMetadata={details.video_metadata} /> : null}

            <div className="job-info-block">
              <div className="panel-kicker">PROMPT · {String(details.prompt || job.prompt || "").length.toLocaleString("vi-VN")} KÝ TỰ</div>
              <pre className="job-info-prompt">{details.prompt || job.prompt || "—"}</pre>
            </div>

            {jobInfo.loading ? (
              <div className="job-info-block job-info-loading"><LoaderCircle size={15} className="spin" /><span>Đang tải cấu hình và danh sách ảnh đã lưu…</span></div>
            ) : null}
            {jobInfo.error ? (
              <div className="job-info-error"><CircleAlert size={14} /><span>{jobInfo.error}</span></div>
            ) : null}

            {references.length ? (
              <div className="job-info-block">
                <div className="panel-kicker">ẢNH THAM CHIẾU ĐÃ LƯU · {references.length}</div>
                <div className="job-info-reference-preview-grid">
                  {references.map((reference, index) => {
                    const url = String(reference || "");
                    const name = String(referenceNames[index] || `Ảnh tham chiếu ${index + 1}`);
                    return (
                      <MuseReferencePreview
                        key={`${index}-${url}`}
                        url={url}
                        name={name}
                        index={index}
                      />
                    );
                  })}
                </div>
                {uploadMatch ? (
                  <div className="job-info-warning" role="note">
                    <CircleAlert size={14} />
                    <span>Gateway vẫn lưu {references.length} ảnh cho job. Muse chỉ nhận diện {uploadMatch[1]}/{uploadMatch[2]} ảnh trong khung chat nên prompt chưa được gửi.</span>
                  </div>
                ) : null}
              </div>
            ) : !jobInfo.loading && Number(job.reference_count || 0) > 0 ? (
              <div className="job-info-block job-info-muted">Job có {Number(job.reference_count)} ảnh tham chiếu, nhưng chưa tải được chi tiết danh sách ảnh.</div>
            ) : null}

            {job.error ? (
              <div className="job-info-error"><CircleAlert size={14} /><span>{job.error}</span></div>
            ) : null}
          </div>
        </section>
      </div>,
      document.body,
    );
  }

  async function downloadMuseJobs(ids) {
    if (historyActionsBusy) return;
    const selectedIds = new Set(ids);
    const museJobsById = new Map(deletableJobs.map((job) => [String(job.id), { source: "muse", job }]));
    const flowJobsById = new Map(deletableFlowJobs.map((job) => [String(job.id), { source: "flow", job }]));
    const targets = Array.from(selectedIds, (id) => flowJobsById.get(id) || museJobsById.get(id)).filter(Boolean);
    if (!targets.length) return;

    setDownloadingJobs(true);
    setError("");
    let started = 0;
    try {
      for (const [index, target] of targets.entries()) {
        const { source, job } = target;
        const href = source === "flow" ? getFlowImageDownloadUrl(job) : getMuseDownloadUrl(job, index + 1);
        if (!href) continue;
        const anchor = document.createElement("a");
        anchor.href = href;
        anchor.download = source === "flow" ? getFlowImageFilename(job) : getMuseResultFilename(job, index + 1);
        if (source === "flow") anchor.target = "_blank";
        anchor.rel = "noreferrer";
        document.body.appendChild(anchor);
        anchor.click();
        anchor.remove();
        started += 1;
        setNotice(`Đang gửi yêu cầu tải ${started}/${targets.length} tệp...`);
        if (index < targets.length - 1) {
          await new Promise((resolve) => window.setTimeout(resolve, 300));
        }
      }
      setNotice(started
        ? `Đã gửi yêu cầu tải ${started} tệp. Nếu trình duyệt hỏi, hãy cho phép tải nhiều tệp.`
        : "Không tìm thấy tệp hợp lệ để tải.");
    } catch (downloadError) {
      setError(downloadError?.message || "Không thể tải các tệp đã chọn.");
    } finally {
      setDownloadingJobs(false);
    }
  }

  queueActionHandlersRef.current = { loadSimilarMuseJob, retryMuseJob, downloadMuseJobs };

  useEffect(() => {
    if (!historyOnly || !queueAction || !targetJobId || !historyLoaded || loadingJobs || historyActionsBusy) return;
    const actionKey = `${targetJobId}:${queueAction}`;
    if (handledQueueActionRef.current === actionKey) return;
    const job = mediaJobs.find((item) => String(item.id) === String(targetJobId));
    if (!job) return;
    handledQueueActionRef.current = actionKey;
    void (async () => {
      const actionHandlers = queueActionHandlersRef.current;
      if (queueAction === "similar") await actionHandlers?.loadSimilarMuseJob(job);
      else if (queueAction === "retry") await actionHandlers?.retryMuseJob(job);
      else if (queueAction === "download") await actionHandlers?.downloadMuseJobs([job.id]);
      onQueueActionConsumed?.();
    })();
  }, [historyActionsBusy, historyLoaded, historyOnly, loadingJobs, mediaJobs, onQueueActionConsumed, queueAction, targetJobId]);

  async function deleteSelectedMuseJobs() {
    const ids = selectedDeletableIds;
    if (!ids.length || historyActionsBusy) return;
    const museIds = ids.filter((id) => deletableJobs.some((job) => String(job.id) === id));
    const flowIds = ids.filter((id) => deletableFlowJobs.some((job) => String(job.id) === id));
    const mediaLabel = mediaType === "image" ? "ảnh" : "video";
    if (!window.confirm(
      `Xoá ${ids.length} ${mediaLabel} Muse/Flow đã hoàn tất khỏi lịch sử và xoá tệp kết quả trên Gateway?`
    )) return;

    setDeletingJobs(true);
    setNotice(`Đang xoá ${ids.length} ${mediaLabel} Muse/Flow đã chọn...`);
    setError("");
    try {
      const requests = [];
      if (museIds.length) requests.push({
        source: "Muse",
        promise: fetch("/api/muse/jobs/bulk-delete", {
          method: "POST",
          cache: "no-store",
          headers: { ...headers, "Content-Type": "application/json" },
          body: JSON.stringify({ media_type: mediaType, task_ids: museIds }),
          signal: AbortSignal.timeout(30000),
        }).then(readJson),
      });
      if (flowIds.length) requests.push({
        source: "Flow",
        promise: fetch("/api/flow/images/jobs/bulk-delete", {
          method: "POST",
          cache: "no-store",
          headers: { ...headers, "Content-Type": "application/json" },
          body: JSON.stringify({ ids: flowIds }),
          signal: AbortSignal.timeout(30000),
        }).then(readJson),
      });
      const results = await Promise.all(requests.map(async ({ source, promise }) => {
        try {
          return { source, payload: await promise };
        } catch (requestError) {
          return { source, error: requestError?.message || `Không thể xoá kết quả ${source}.` };
        }
      }));
      const deletedIds = new Set(results.flatMap(({ payload }) => Array.isArray(payload?.deleted) ? payload.deleted.map(String) : []));
      deletedIds.forEach((id) => deletedJobIdsRef.current.add(id));
      setJobs((current) => current.filter((job) => !deletedIds.has(String(job.id))));
      setFlowJobs((current) => current.filter((job) => !deletedIds.has(String(job.id))));
      setSelection((current) => current.mediaType === mediaType
        ? { ...current, ids: current.ids.filter((id) => !deletedIds.has(id)) }
        : current);

      const fileCount = results.reduce((count, { payload }) => count + (Array.isArray(payload?.file_deleted) ? payload.file_deleted.length : 0), 0);
      setNotice(`Đã xoá ${deletedIds.size}/${ids.length} mục${fileCount ? ` và ${fileCount} tệp kết quả` : ""}.`);
      const skipped = results.flatMap(({ payload }) => Array.isArray(payload?.skipped) ? payload.skipped : []);
      const fileErrors = results.flatMap(({ payload }) => Array.isArray(payload?.file_errors) ? payload.file_errors : []);
      const requestErrors = results.filter((result) => result.error);
      if (skipped.length || fileErrors.length || requestErrors.length) {
        const details = [
          ...skipped,
          ...fileErrors,
          ...requestErrors.map((result) => ({ error: `${result.source}: ${result.error}` })),
        ]
          .slice(0, 3)
          .map((item) => item.error || "Không thể xoá tệp")
          .join(" · ");
        setError(`Còn ${skipped.length + fileErrors.length + requestErrors.length} mục chưa xoá được${details ? `: ${details}` : ""}.`);
      } else if (!deletedIds.size) {
        setError("Không có kết quả nào được xoá.");
      }
    } catch (deleteError) {
      setNotice("");
      setError(deleteError?.message || "Không thể xoá ảnh Muse/Flow đã chọn.");
    } finally {
      setDeletingJobs(false);
    }
  }

  const uploadReferenceFiles = useCallback(async (incomingFiles, incomingUrls = []) => {
    if (referenceUploadLockRef.current) {
      setError("Ảnh tham chiếu đang được tải lên; đợi hoàn tất rồi thêm ảnh tiếp.");
      return;
    }
    const seenFiles = new Set();
    const files = Array.from(incomingFiles || []).filter((file) => {
      if (!isImageFileLike(file)) return false;
      const key = imageFileTransferKey(file);
      if (seenFiles.has(key)) return false;
      seenFiles.add(key);
      return true;
    });
    const urls = [...new Set(Array.from(incomingUrls || []).map((url) => String(url || "").trim()).filter(Boolean))];
    const inputCount = files.length + urls.length;
    if (!inputCount) return;
    const remaining = 30 - uniqueReferenceImageList.length;
    if (inputCount > remaining) {
      setError(`Có thể dùng tối đa 30 ảnh tham chiếu; hiện còn chỗ cho ${remaining} ảnh.`);
      return;
    }
    const oversized = files.find((file) => Number(file.size || 0) > CLIENT_MAX_RAW_INPUT_BYTES);
    if (oversized) {
      setError(`Ảnh “${oversized.name || "không tên"}” quá lớn (tối đa 100 MB trước khi nén).`);
      return;
    }

    referenceUploadLockRef.current = true;
    setReferenceUploading(true);
    setNotice("");
    setError("");
    try {
      const compressionProfile = mediaType === "image" && imageProvider === "flow" ? "flow" : "muse";
      const prepared = files.length
        ? await compressReferenceImageFiles(files, compressionProfile, {
          existingCount: uniqueReferenceImageList.length,
        })
        : { files: [], compressedCount: 0, originalBytes: 0, compressedBytes: 0 };
      const uploadFiles = prepared.files;
      const oversizedAfterCompress = uploadFiles.find((file) => Number(file.size || 0) > 25 * 1024 * 1024);
      if (oversizedAfterCompress) {
        setError(`Ảnh “${oversizedAfterCompress.name || "không tên"}” vượt giới hạn 25 MB sau khi nén.`);
        return;
      }

      const formData = new FormData();
      uploadFiles.forEach((file) => formData.append("files", file, file.name || "muse-reference.png"));
      urls.forEach((url) => formData.append("source_urls", url));
      const headers = maiVideoHeaders();
      const uploadResponse = await fetch("/api/media/upload", {
        method: "POST",
        cache: "no-store",
        headers,
        body: formData,
        signal: AbortSignal.timeout(300000),
      });
      const uploadPayload = await uploadResponse.json().catch(() => ({}));
      if (!uploadResponse.ok) {
        throw new Error(uploadPayload.error || uploadPayload.detail || "Không thể tải ảnh vào thư viện MaiVideo.");
      }

      const uploadedItems = Array.isArray(uploadPayload.items)
        ? uploadPayload.items
        : uploadPayload.item ? [uploadPayload.item] : [];
      const libraryResponse = await fetch("/api/media/images", {
        cache: "no-store",
        headers,
        signal: AbortSignal.timeout(30000),
      });
      const libraryPayload = await libraryResponse.json().catch(() => ({}));
      if (!libraryResponse.ok) {
        throw new Error(libraryPayload.error || libraryPayload.detail || "Ảnh đã tải lên nhưng không đọc được URL thư viện.");
      }
      const libraryItems = Array.isArray(libraryPayload.items) ? libraryPayload.items : [];
      const resolved = Array.from({ length: inputCount }, (_, index) => {
        const uploaded = uploadedItems[index] || {};
        const sourceName = uploadFiles[index]?.name || uploaded.original_file_name || "";
        const uploadedKeys = new Set(mediaItemKeys(uploaded));
        const libraryItem = libraryItems.find((candidate) => (
          mediaItemKeys(candidate).some((key) => uploadedKeys.has(key))
        )) || libraryItems.find((candidate) => (
          String(candidate.original_file_name || candidate.originalFileName || candidate.file_name || "")
            .toLowerCase() === String(sourceName || "").toLowerCase()
        ));
        const item = libraryItem || uploaded;
        const url = String(item.publicUrl || item.public_url || item.file_url || uploaded.publicUrl || uploaded.public_url || uploaded.file_url || "").trim();
        if (!/^https?:\/\//i.test(url)) {
          throw new Error(`Không tìm thấy URL tải được cho ảnh “${sourceName || `ảnh ${index + 1}`}”. Tải lại thư viện rồi thử lại.`);
        }
        return {
          url,
          name: String(sourceName || item.original_file_name || item.file_name || `Ảnh tham chiếu ${index + 1}`),
          previewUrl: String(item.previewUrl || item.thumbnail || ""),
        };
      });
      const uniqueResolved = [...new Map(resolved.map((item) => [item.url, item])).values()];
      const existingUrls = new Set(uniqueReferenceImageList.map((item) => item.url));
      const newItems = uniqueResolved.filter((item) => !existingUrls.has(item.url));
      setReferenceImages((current) => {
        const currentUrls = new Set(current.map((item) => item.url));
        return uniqueReferenceImages([...current, ...newItems.filter((item) => !currentUrls.has(item.url))]);
      });
      const compressionNote = prepared.compressedCount > 0 && prepared.compressedBytes < prepared.originalBytes
        ? ` (đã tự nén ảnh phù hợp ${compressionProfile === "flow" ? "Flow" : "Muse"})`
        : "";
      setNotice(newItems.length
        ? "Đã thêm " + newItems.length + " ảnh tham chiếu" + (uniqueResolved.length > newItems.length ? "; bỏ qua " + (uniqueResolved.length - newItems.length) + " ảnh trùng" : "") + compressionNote + "."
        : "Ảnh này đã có trong danh sách tham chiếu nên được bỏ qua.");
    } catch (uploadError) {
      setError(uploadError?.name === "TimeoutError"
        ? "Tải ảnh tham chiếu quá lâu; thử giảm số lượng hoặc kích thước ảnh."
        : uploadError?.message || "Không thể tải ảnh tham chiếu.");
    } finally {
      referenceUploadLockRef.current = false;
      setReferenceUploading(false);
    }
  }, [imageProvider, mediaType, uniqueReferenceImageList]);

  const pasteReferenceImage = useCallback((event) => {
    const files = transferImageFiles(event.clipboardData);
    const pasteTargetIsDropzone = Boolean(event.target?.closest?.(".muse-reference-dropzone"));
    const urls = files.length || !pasteTargetIsDropzone ? [] : transferImageUrls(event.clipboardData);
    if (!files.length && !urls.length) return;
    event.preventDefault();
    void uploadReferenceFiles(files, urls);
  }, [uploadReferenceFiles]);

  const dropReferenceImage = useCallback((event) => {
    event.preventDefault();
    setReferenceDragActive(false);
    const files = transferImageFiles(event.dataTransfer);
    const urls = files.length ? [] : transferImageUrls(event.dataTransfer);
    if (files.length || urls.length) {
      void uploadReferenceFiles(files, urls);
    }
  }, [uploadReferenceFiles]);

  const loadReferenceLibrary = useCallback(async () => {
    setReferenceLibraryLoading(true);
    setReferenceLibraryError("");
    try {
      const response = await fetch("/api/media/images", {
        cache: "no-store",
        headers: maiVideoHeaders(),
        signal: AbortSignal.timeout(30000),
      });
      const payload = await response.json().catch(() => ({}));
      if (!response.ok) {
        throw new Error(payload.error || payload.detail || "Không đọc được thư viện ảnh MaiVideo.");
      }
      setReferenceLibraryImages(Array.isArray(payload.items) ? payload.items : []);
    } catch (libraryError) {
      setReferenceLibraryError(libraryError?.name === "TimeoutError"
        ? "Đọc thư viện ảnh MaiVideo quá lâu. Hãy thử tải lại."
        : libraryError?.message || "Không đọc được thư viện ảnh MaiVideo.");
    } finally {
      setReferenceLibraryLoading(false);
    }
  }, []);

  function openReferenceLibrary() {
    setReferenceLibraryOpen(true);
    setReferenceLibrarySelectedIds([]);
    setReferenceLibrarySearch("");
    void loadReferenceLibrary();
  }

  function toggleReferenceLibraryImage(item) {
    const id = mediaLibraryItemId(item);
    const url = String(item?.publicUrl || item?.public_url || item?.file_url || "").trim();
    if (!id || !url || uniqueReferenceImageList.some((reference) => reference.url === url)) return;
    if (referenceLibrarySelectedIds.includes(id)) {
      setReferenceLibrarySelectedIds((current) => current.filter((selectedId) => selectedId !== id));
      return;
    }
    const remaining = Math.max(0, 30 - uniqueReferenceImageList.length);
    if (referenceLibrarySelectedIds.length >= remaining) {
      setReferenceLibraryError(`Có thể dùng tối đa 30 ảnh tham chiếu; hiện còn chỗ cho ${remaining} ảnh.`);
      return;
    }
    setReferenceLibraryError("");
    setReferenceLibrarySelectedIds((current) => [...current, id]);
  }

  function addReferenceLibrarySelection() {
    const selected = referenceLibraryImages.filter((item) => referenceLibrarySelectedIds.includes(mediaLibraryItemId(item)));
    const additions = selected.map((item) => ({
      url: String(item.publicUrl || item.public_url || item.file_url || "").trim(),
      name: mediaLibraryItemName(item),
      previewUrl: String(item.previewUrl || item.thumbnail || ""),
    })).filter((item) => /^https?:\/\//i.test(item.url));
    const existingUrls = new Set(uniqueReferenceImageList.map((item) => item.url));
    const uniqueAdditions = additions.filter((item) => !existingUrls.has(item.url));
    if (!uniqueAdditions.length) {
      setReferenceLibraryError("Hãy chọn ít nhất một ảnh hợp lệ từ thư viện.");
      return;
    }
    setReferenceImages((current) => uniqueReferenceImages([...current, ...uniqueAdditions]));
    setNotice(`Đã thêm ${uniqueAdditions.length} ảnh từ thư viện MaiVideo.`);
    setError("");
    setReferenceLibraryOpen(false);
    setReferenceLibrarySelectedIds([]);
  }

  function removeReferenceImage(url) {
    setReferenceImages((current) => current.filter((item) => item.url !== url));
  }

  async function submitMusePrompt(event) {
    event.preventDefault();
    setNotice("");
    setError("");
    const flowRequest = mediaType === "image" && imageProvider === "flow";
    const flowPrompt = flowRequest ? flowPrompts[0] || "" : "";
    if (flowRequest && flowPrompts.length > 1) {
      setError("Mỗi lần gửi Flow chỉ nhận một prompt. Hãy gửi từng ảnh riêng.");
      return;
    }
    if (flowRequest && !flowPrompt) {
      setError("Hãy nhập prompt tạo ảnh.");
      return;
    }
    if (!flowRequest && !prompt) {
      setError(`Hãy nhập prompt tạo ${mediaType === "image" ? "ảnh" : "video"}.`);
      return;
    }
    if (flowRequest && flowPrompt.length > MAX_MUSE_PROMPT_CHARS) {
      setError(`Prompt Flow tối đa ${MAX_MUSE_PROMPT_CHARS.toLocaleString("vi-VN")} ký tự.`);
      return;
    }
    if (accountReadinessBlocked) {
      setError(accountReadinessMessage || `Tài khoản ${flowRequest ? "Google Flow" : "Muse.ai"} chưa sẵn sàng.`);
      return;
    }
    if (!flowRequest && prompt.length > MAX_MUSE_PROMPT_CHARS) {
      setError(`Prompt Muse tối đa ${MAX_MUSE_PROMPT_CHARS.toLocaleString("vi-VN")} ký tự.`);
      return;
    }
    if (referenceUploading) {
      setError("Đợi tải ảnh tham chiếu hoàn tất rồi gửi yêu cầu.");
      return;
    }
    setSubmitting(true);
    try {
      const endpoint = flowRequest ? "/api/flow/images/generations" : "/api/muse/generations";
      const response = await fetch(endpoint, {
        method: "POST",
        cache: "no-store",
        headers: { ...headers, "Content-Type": "application/json" },
        body: JSON.stringify(flowRequest ? {
          prompt: flowPrompt,
          model: flowModel,
          ratio,
          reference_images: uniqueReferenceImageList.map((item) => item.url),
          reference_image_names: uniqueReferenceImageList.map((item) => item.name),
        } : {
          media_type: mediaType,
          prompt,
          duration: mediaType === "video" ? duration : null,
          ratio,
          reference_images: uniqueReferenceImageList.map((item) => item.url),
          reference_image_names: uniqueReferenceImageList.map((item) => item.name),
          reference_image_mode: mediaType === "video" ? referenceImageMode : "none",
          character_color_description: mediaType === "video" && referenceImageMode === "sketch"
            ? characterColorDescription
            : "",
        }),
        signal: AbortSignal.timeout(75000),
      });
      const payload = await readJson(response);
      const mediaLabel = mediaType === "image" ? "ảnh" : "video";
      const accepted = flowRequest
        ? Number(payload.summary?.accepted || payload.accepted || payload.jobs?.length || 0)
        : payload.id ? 1 : Number(payload.summary?.accepted || 0);
      setNotice(flowRequest
        ? `Đã xếp hàng ${accepted} ảnh Google Flow · ${flowModelLabel(flowModel)}.`
        : `Đã xếp hàng ${accepted} ${mediaLabel} Muse.`);
      setPromptDrafts((current) => ({ ...current, [mediaType]: "" }));
      if (mediaType === "image" && imageHistoryPage !== 0) setImageHistoryPage(0);
      else if (flowRequest) await loadFlowJobs({ quiet: true });
      else await loadJobs({ quiet: true });
    } catch (submitError) {
      setError(submitError?.message || `Không gửi được yêu cầu ${flowRequest ? "Google Flow" : "Muse"}.`);
    } finally {
      setSubmitting(false);
    }
  }

  async function importPromptFile(event) {
    const input = event.currentTarget;
    const file = input.files?.[0];
    if (!file) return;
    const targetMediaType = mediaType;
    setNotice("");
    setError("");
    try {
      if (file.size > 1_200_000) throw new Error("File .txt tối đa 1,2 MB.");
      const content = await file.text();
      setPromptDrafts((current) => ({ ...current, [targetMediaType]: content }));
      const importedPrompt = content.trim();
      if (importedPrompt.length > MAX_MUSE_PROMPT_CHARS) {
        setError(`Prompt trong ${file.name} vượt giới hạn ${MAX_MUSE_PROMPT_CHARS.toLocaleString("vi-VN")} ký tự.`);
      } else {
        setNotice(`Đã nhập nội dung ${file.name} thành một prompt; các dòng mới được giữ nguyên.`);
      }
    } catch (importError) {
      setError(importError?.message || "Không đọc được file prompt.");
    } finally {
      input.value = "";
    }
  }

  return (
    <section className={`muse-studio-page${singleJobView ? " muse-single-job-view" : ""}`}>
      {!embedded ? <div className="page-intro muse-page-intro">
        <div>
          <div className="panel-kicker">{historyOnly ? "MUSE VIDEO QUEUE" : mediaType === "image" ? "IMAGE STUDIO" : "MUSE STUDIO"}</div>
          <h1>{historyOnly ? "Hàng đợi Muse.ai" : mediaType === "image" ? "Tạo ảnh" : "Tạo video Muse.ai"}</h1>
        </div>
        <div className="intro-badge muse-brand-badge"><Sparkles size={14} />
          {mediaType === "image" && !historyOnly
            ? isFlowImage ? `Google Flow · ${flowModelLabel(flowModel)}` : "Muse.ai"
            : "Muse.ai"}
        </div>
      </div> : null}

      {notice ? <div className="muse-message muse-message-success"><CheckCircle2 size={15} /><span>{notice}</span></div> : null}
      {error ? <div className="muse-message muse-message-error"><CircleAlert size={15} /><span>{error}</span></div> : null}

      {!historyOnly ? <form className="muse-composer-layout" onSubmit={submitMusePrompt} onPaste={pasteReferenceImage}>
        <section className="panel muse-prompt-panel">
          <div className="panel-heading">
            <div><div className="panel-kicker">01 · INPUT</div><h2>Prompt tạo {mediaType === "image" ? "ảnh" : "video"}</h2></div>
            <label className="button button-secondary file-button muse-import-button">
              <FileUp size={14} /> Nhập .txt
              <input type="file" accept=".txt,text/plain" onChange={importPromptFile} aria-label="Nhập file prompt dạng .txt" />
            </label>
          </div>
          <textarea
            id="muse-prompt"
            value={promptText}
            onChange={(event) => setPromptDrafts((current) => ({ ...current, [mediaType]: event.target.value }))}
            placeholder={mediaType === "image"
              ? isFlowImage ? "Nhập một prompt cho một ảnh Flow..." : "Nhập prompt tạo ảnh..."
              : "Nhập prompt tạo video..."}
            maxLength={activePromptLimit}
            spellCheck="false"
          />
          <div className="muse-prompt-footer">
            <span className={invalidFlowPrompt || (!isFlowImage && prompt.length > MAX_MUSE_PROMPT_CHARS) ? "muse-prompt-count muse-prompt-count-over" : "muse-prompt-count"}>
              <i /> {activePromptCount} prompt · {prompt.length.toLocaleString("vi-VN")}/{activePromptLimit.toLocaleString("vi-VN")} ký tự
            </span>
            <button className="text-button" type="button" onClick={() => setPromptDrafts((current) => ({ ...current, [mediaType]: "" }))} disabled={!promptText}><Trash2 size={12} /> Xóa tất cả</button>
          </div>
          {isFlowImage && flowPrompts.length > 1 ? <small className="muse-prompt-validation" role="alert">Mỗi lần gửi chỉ tạo một ảnh Flow. Hãy giữ lại một prompt và gửi riêng từng ảnh.</small> : null}
          <div className="muse-reference-block">
            <div className="subsection-heading">
              <div><ImagePlus size={15} /><strong>Ảnh tham chiếu <span>(tuỳ chọn)</span></strong></div>
              <span className="subsection-hint">{uniqueReferenceImageList.length}/30 ảnh</span>
            </div>
            <div
              className={`media-dropzone media-dropzone-inline muse-reference-dropzone${referenceDragActive ? " media-dropzone-active" : ""}`}
              tabIndex={0}
              aria-label="Vùng ảnh tham chiếu. Dán ảnh hoặc kéo thả ảnh từ Google hay trang web khác."
              onDragEnter={(event) => { event.preventDefault(); setReferenceDragActive(true); }}
              onDragOver={(event) => { event.preventDefault(); setReferenceDragActive(true); }}
              onDragLeave={(event) => {
                const nextTarget = event.relatedTarget;
                if (!nextTarget || !event.currentTarget.contains(nextTarget)) setReferenceDragActive(false);
              }}
              onDrop={(event) => {
                dropReferenceImage(event);
              }}
            >
              <input
                ref={referenceFileInputRef}
                className="media-file-input"
                type="file"
                accept="image/*"
                multiple
                onChange={(event) => {
                  void uploadReferenceFiles(event.currentTarget.files);
                  event.currentTarget.value = "";
                }}
              />
              <div className="media-dropzone-icon"><Upload size={14} /></div>
              <div className="media-dropzone-copy">
                <strong>Kéo thả hoặc dán ảnh từ Google/trang web</strong>
                <span>Ctrl/Cmd+V hoặc kéo ảnh trực tiếp vào đây</span>
              </div>
              <div className="media-dropzone-actions">
                <button
                  type="button"
                  className="button button-secondary"
                  onClick={() => referenceFileInputRef.current?.click()}
                  disabled={referenceUploading || uniqueReferenceImageList.length >= 30}
                >
                  {referenceUploading ? <LoaderCircle size={12} className="spin" /> : <ImagePlus size={12} />}
                  {referenceUploading ? "Đang tải..." : "Upload"}
                </button>
                <button
                  type="button"
                  className="button button-secondary reference-library-button"
                  onClick={openReferenceLibrary}
                  disabled={referenceUploading || uniqueReferenceImageList.length >= 30}
                  title="Chọn ảnh từ thư viện MaiVideo"
                >
                  <ImageIcon size={12} /> Thư viện
                </button>
              </div>
            </div>
            {uniqueReferenceImageList.length ? (
              <div className="muse-reference-list" aria-label="Ảnh tham chiếu đã chọn">
                {uniqueReferenceImageList.map((item, index) => (
                  <div className="muse-reference-chip" key={`${item.url}-${index}`} title={item.name}>
                    {item.previewUrl
                      ? <Image src={item.previewUrl} alt={item.name} width={34} height={34} unoptimized />
                      : <span className="muse-reference-chip-icon"><ImageIcon size={14} /></span>}
                    <span>{item.name}</span>
                    <button type="button" onClick={() => removeReferenceImage(item.url)} aria-label={`Bỏ ảnh ${item.name}`} title="Bỏ ảnh"><X size={12} /></button>
                  </div>
                ))}
              </div>
            ) : null}
          </div>
        </section>

        <aside className="panel muse-config-panel">
          <div className="panel-heading muse-config-heading">
            <div><div className="panel-kicker">02 · GENERATE</div><h2>Chạy tạo</h2></div>
            <button className="icon-button-small muse-icon-refresh" type="button" onClick={() => void (isFlowImage ? loadFlowJobs() : loadJobs())} disabled={isFlowImage ? loadingFlowJobs : loadingJobs} aria-label="Làm mới hàng đợi">
              <RefreshCw size={14} className={(isFlowImage ? loadingFlowJobs : loadingJobs) ? "spin" : ""} />
            </button>
          </div>

          {videoProviderPicker}

          {mediaType === "image" ? (
            <div className="option-group muse-option-group">
              <label className="option-label" htmlFor="image-provider">Nguồn tạo ảnh</label>
              <select id="image-provider" className="flow-config-select" value={imageProvider} onChange={(event) => setImageProvider(event.target.value)}>
                <option value="muse">Muse.ai</option>
                <option value="flow">Google Flow</option>
              </select>
              <p className="flow-prompt-hint">Chọn nguồn tạo ảnh và model để gửi yêu cầu đến profile tương ứng.</p>
            </div>
          ) : null}

          {accountReadinessMessage ? (
            <div className="muse-account-readiness-error" role="alert">
              <CircleAlert size={14} />
              <span>{accountReadinessMessage} <a href="/tai-khoan-seedance">Mở Tài khoản Muse và Flow</a></span>
            </div>
          ) : null}

          {isFlowImage ? (
            <>
              <div className="option-group muse-option-group">
                <label className="option-label" htmlFor="flow-image-model">Model ảnh</label>
                <select id="flow-image-model" className="flow-config-select" value={flowModel} onChange={(event) => setFlowModel(event.target.value)}>
                  {FLOW_IMAGE_MODELS.map((model) => <option key={model.value} value={model.value}>{model.label}</option>)}
                </select>
                <p className="flow-prompt-hint">Tự điều phối đến tài khoản Flow đang bật, tối đa 5 job cùng lúc trên mỗi tài khoản.</p>
              </div>
            </>
          ) : null}

          {mediaType === "video" ? (
            <div className="option-group muse-option-group">
              <label className="option-label" htmlFor="muse-video-duration" id="muse-duration-label">Thời lượng</label>
              <div className="flow-duration-picker">
                <input
                  id="muse-video-duration"
                  type="range"
                  min={5}
                  max={30}
                  step={1}
                  value={duration}
                  onChange={(event) => setDuration(Number(event.target.value))}
                  aria-label="Thời lượng video Muse"
                  aria-valuetext={`${duration} giây`}
                  data-duration={duration}
                />
                <output htmlFor="muse-video-duration">{duration}s</output>
              </div>
              <div className="flow-duration-scale" aria-hidden="true"><span>5s</span><span>15s</span><span>30s</span></div>
            </div>
          ) : null}

          <div className="option-group muse-option-group">
            <label className="option-label" id="muse-ratio-label">Tỷ lệ khung hình</label>
            <div className="ratio-options" role="group" aria-labelledby="muse-ratio-label">
              {RATIOS.map((value) => (
                <button type="button" key={value} className={`ratio-option${ratio === value ? " ratio-selected" : ""}`} aria-pressed={ratio === value} onClick={() => setRatio(value)}>
                  <span className={`ratio-shape ratio-shape-${value.replace(":", "-")}`} /> {value}
                </button>
              ))}
            </div>
          </div>

          {mediaType === "video" ? (
            <div className="option-group muse-option-group">
              <span className="option-label" id="muse-reference-mode-label">Xử lý ảnh tham chiếu</span>
              <div className="reference-mode-options" role="group" aria-labelledby="muse-reference-mode-label">
                <button type="button" className={`reference-mode-option${referenceImageMode === "sketch" ? " reference-mode-selected" : ""}`} aria-pressed={referenceImageMode === "sketch"} onClick={() => setReferenceImageMode("sketch")}>
                  <span className="model-radio"><span /></span>
                  <span className="model-copy"><strong>Tạo ảnh chì đen trắng</strong></span>
                </button>
                <button type="button" className={`reference-mode-option${referenceImageMode === "none" ? " reference-mode-selected" : ""}`} aria-pressed={referenceImageMode === "none"} onClick={() => setReferenceImageMode("none")}>
                  <span className="model-radio"><span /></span>
                  <span className="model-copy"><strong>Không tạo</strong></span>
                </button>
              </div>
              {referenceImageMode === "sketch" ? (
                <label className="character-color-field">
                  <span>Mô tả màu nhân vật <em>(tuỳ chọn)</em></span>
                  <input value={characterColorDescription} maxLength={800} onChange={(event) => setCharacterColorDescription(event.target.value)} />
                </label>
              ) : null}
            </div>
          ) : null}

          <div className="muse-queue-card">
            <div className="muse-queue-card-title">
              <span>{mediaType === "video" ? "Hàng đợi video" : "Hàng đợi"}</span>
              {mediaType === "video"
                ? <button type="button" onClick={onOpenQueue} disabled={!onOpenQueue} title="Mở lịch sử và trạng thái video Muse"><ArrowUpRight size={12} /> Xem hàng đợi</button>
                : <button type="button" onClick={() => void (isFlowImage ? loadFlowJobs() : loadJobs())} disabled={isFlowImage ? loadingFlowJobs : loadingJobs}><RefreshCw size={12} className={(isFlowImage ? loadingFlowJobs : loadingJobs) ? "spin" : ""} /> Làm mới</button>}
            </div>
            <div className="muse-queue-summary">
              <span><strong>{isFlowImage ? flowJobs.length : mediaJobs.length}</strong> {mediaType === "image" ? "ảnh trên trang" : "video"}</span>
              <span><strong>{isFlowImage ? activeFlowCount : activeMediaCount}</strong> đang chạy{mediaType === "image" ? " trên trang" : ""}</span>
            </div>
          </div>

          <div className="muse-submit-zone">
            <button className="button button-submit" type="submit" disabled={submitting || referenceUploading || accountReadinessBlocked || (isFlowImage ? invalidFlowPrompt : !prompt || prompt.length > MAX_MUSE_PROMPT_CHARS)}>
              {submitting ? <LoaderCircle size={15} className="spin" /> : <Send size={14} />}
              {submitting
                ? "Đang gửi yêu cầu..."
                : isFlowImage
                  ? "Tạo 1 ảnh Flow"
                  : `Tạo 1 ${mediaType === "image" ? "ảnh" : "video"}`}
            </button>
          </div>
        </aside>
      </form> : null}

      {historyOnly || mediaType === "image" ? <div className="panel muse-results-panel">
        <div className="panel-heading">
          <div>
            <div className="panel-kicker">{singleJobView ? "MUSE VIDEO DETAIL" : historyOnly ? "MUSE VIDEO QUEUE" : "RECENT TASKS"}</div>
            <h2>{singleJobView ? "Thông tin video Muse" : historyOnly ? "Video Muse.ai đã gửi" : "Lịch sử tạo ảnh"}</h2>
          </div>
          <div className="muse-history-summary">
            {!historyLoaded ? <span className="muse-count-pill">{historyLoadError ? "Chưa tải được" : "Đang tải..."}</span> : mediaType === "image" ? <span className="muse-count-pill">{imageHistoryTotal} {imageHistoryLegacy ? "ảnh gần nhất" : "ảnh"}</span> : <span className="muse-count-pill">{mediaJobs.length} / 200 gần nhất</span>}
            {mediaType === "image" && !historyOnly ? <span className="muse-count-pill">Tự xoá sau 3 ngày</span> : null}
            {historyLoaded && (historyOnly ? <span className="muse-count-pill">{activeMediaCount} đang chạy</span> : mediaType === "image" ? <span className="muse-count-pill">{imageHistoryActiveTotal ?? visibleActiveCount} đang chạy</span> : null)}
          </div>
        </div>
        <div className="muse-history-toolbar">
          {(imageHistoryFiltersEnabled || historyOnly) ? (
            <div className="muse-history-filter-row" aria-label="Bộ lọc lịch sử">
              {imageHistoryFiltersEnabled ? <div className="muse-history-filter-title"><Filter size={14} /><strong>Bộ lọc</strong></div> : null}
              {historyOnly || (isAdmin && mediaType === "image") ? (
                <label className="muse-filter-field muse-filter-owner">
                  <span>Người dùng</span>
                  <select
                    value={ownerFilter}
                    onChange={(event) => {
                      setOwnerFilter(event.target.value);
                      setImageHistoryPage(0);
                      setSelection({ mediaType, ids: [] });
                    }}
                    aria-label={historyOnly ? "Lọc video Muse theo người dùng" : "Lọc ảnh theo người dùng"}
                  >
                    <option value="all">Tất cả email</option>
                    {owners.map((owner) => (
                      <option value={owner.ownerId} key={owner.ownerId}>{owner.email || owner.label} · {owner.count}</option>
                    ))}
                  </select>
                </label>
              ) : null}
              {imageHistoryFiltersEnabled ? (
                <>
                  <label className="muse-filter-field">
                    <span>Nguồn</span>
                    <select value={historyProviderFilter} onChange={(event) => {
                      setHistoryProviderFilter(event.target.value);
                      setImageHistoryPage(0);
                      setSelection({ mediaType, ids: [] });
                    }} aria-label="Lọc ảnh theo nguồn">
                      <option value="all">Tất cả nguồn</option>
                      <option value="muse">Muse.ai</option>
                      <option value="flow">Google Flow</option>
                    </select>
                  </label>
                  <label className="muse-filter-field">
                    <span>Trạng thái</span>
                    <select value={historyStatusFilter} onChange={(event) => {
                      setHistoryStatusFilter(event.target.value);
                      setImageHistoryPage(0);
                      setSelection({ mediaType, ids: [] });
                    }} aria-label="Lọc ảnh theo trạng thái">
                      <option value="all">Tất cả trạng thái</option>
                      <option value="active">Đang chạy</option>
                      <option value="completed">Hoàn tất</option>
                      <option value="failed">Lỗi</option>
                      <option value="cancelled">Đã dừng</option>
                    </select>
                  </label>
                  <label className="muse-filter-search">
                    <Search size={14} />
                    <input
                      type="search"
                      value={historySearch}
                      onChange={(event) => {
                        setHistorySearch(event.target.value);
                        setImageHistoryPage(0);
                        setSelection({ mediaType, ids: [] });
                      }}
                      placeholder="Tìm prompt, profile hoặc model trên toàn lịch sử"
                      aria-label="Tìm prompt, profile hoặc model trên toàn lịch sử"
                    />
                  </label>
                  <span className="muse-filter-result-count">{visibleHistoryItems.length} / {imageHistoryTotal} ảnh</span>
                  {imageHistoryFiltersActive ? (
                    <button className="button button-secondary muse-history-clear-filters" type="button" onClick={() => {
                      setOwnerFilter("all");
                      setHistoryProviderFilter("all");
                      setHistoryStatusFilter("all");
                      setHistorySearch("");
                      setImageHistoryPage(0);
                      setSelection({ mediaType, ids: [] });
                    }}>
                      Xoá lọc
                    </button>
                  ) : null}
                </>
              ) : null}
            </div>
          ) : null}
          <div className="muse-history-actions" aria-label="Thao tác lịch sử ảnh">
            {!historyOnly && mediaType === "image" && bulkDeletableTotal > 0 ? (
              <button
                className="button button-danger"
                type="button"
                onClick={() => void bulkDeleteAllImages()}
                disabled={historyActionsBusy || !historyLoaded}
                title="Xoá hàng loạt tất cả ảnh đã kết thúc khớp bộ lọc hiện tại trên mọi trang (giữ nguyên job đang chạy)"
              >
                {bulkDeletingAllImages ? <LoaderCircle size={13} className="spin" /> : <Trash2 size={13} />}
                {bulkDeletingAllImages
                  ? "Đang xoá hàng loạt..."
                  : imageHistoryFiltersActive
                    ? `Xoá tất cả kết quả lọc (${bulkDeletableTotal})`
                    : `Xoá hàng loạt tất cả (${bulkDeletableTotal})`}
              </button>
            ) : null}
            {isAdmin && !historyOnly && mediaType === "image" ? (
              <button className="button button-danger" type="button" onClick={() => void cancelImageJobsOnPage()}
                disabled={historyActionsBusy || !historyLoaded || visibleActiveCount === 0}
                title="Dừng các job đang chạy trong kết quả đang hiển thị">
                {cancellingImageJobs ? <LoaderCircle size={13} className="spin" /> : <PowerOff size={13} />}
                {cancellingImageJobs ? "Đang dừng..." : `Dừng đang chạy (${visibleActiveCount})`}
              </button>
            ) : null}
            {!historyOnly && mediaType === "image" && cancelledIds.length ? <>
              <button className="button button-secondary" type="button" disabled={historyActionsBusy} onClick={() => setSelection((current) => ({ mediaType, ids: allCancelledSelected ? current.ids.filter((id) => !cancelledIds.includes(id)) : [...new Set([...current.ids, ...cancelledIds])] }))}>
                {allCancelledSelected ? "Bỏ chọn đã dừng" : "Chọn đã dừng"} ({cancelledIds.length})
              </button>
              {selectedCancelledIds.length ? <button className="button button-danger" type="button" disabled={historyActionsBusy} onClick={() => void deleteSelectedCancelledImages()}>
                {deletingCancelledJobs ? <LoaderCircle size={13} className="spin" /> : <Trash2 size={13} />}
                {deletingCancelledJobs ? "Đang xoá..." : `Xoá đã dừng (${selectedCancelledIds.length})`}
              </button> : null}
            </> : null}
            {failedIds.length ? (
              <button className="button button-danger muse-history-delete" type="button" onClick={() => void deleteFailedMuseJobs()} disabled={historyActionsBusy} title="Xoá job ảnh lỗi đang hiển thị từ Muse và Flow">
                {deletingFailedJobs ? <LoaderCircle size={13} className="spin" /> : <Trash2 size={13} />}
                {deletingFailedJobs ? "Đang xoá..." : `Xoá lỗi (${failedIds.length})`}
              </button>
            ) : null}
            {deletableIds.length ? (
              <>
                <button className="button button-secondary muse-history-select-all" type="button" onClick={toggleAllMuseJobs} disabled={historyActionsBusy}>
                  {allDeletableSelected ? "Bỏ chọn hoàn tất" : "Chọn hoàn tất"} ({deletableIds.length})
                </button>
                <button className="button button-secondary muse-history-download" type="button" onClick={() => void downloadMuseJobs(selectedDeletableIds.length ? selectedDeletableIds : deletableIds)} disabled={historyActionsBusy} title={selectedDeletableIds.length ? "Tải các kết quả đã chọn" : "Tải các kết quả hoàn tất đang hiển thị"}>
                  {downloadingJobs ? <LoaderCircle size={13} className="spin" /> : <Download size={13} />}
                  {downloadingJobs ? "Đang tải..." : selectedDeletableIds.length ? `Tải đã chọn (${selectedDeletableIds.length})` : `Tải kết quả (${deletableIds.length})`}
                </button>
                {selectedDeletableIds.length ? (
                  <button className="button button-danger muse-history-delete" type="button" onClick={() => void deleteSelectedMuseJobs()} disabled={historyActionsBusy}>
                    {deletingJobs ? <LoaderCircle size={13} className="spin" /> : <Trash2 size={13} />}
                    {deletingJobs ? "Đang xoá..." : `Xoá đã chọn (${selectedDeletableIds.length})`}
                  </button>
                ) : null}
              </>
            ) : null}
          </div>
        </div>
        {historyLoadError && historyItems.length ? <div className="account-banner account-banner-error" role="alert"><CircleAlert size={16} /><span>Không thể cập nhật lịch sử: {historyLoadError}</span></div> : null}
        {visibleHistoryItems.length ? (
          <div className={`muse-job-list${mediaType === "image" ? " muse-job-list-image" : " muse-job-list-video"}`}>
            {visibleHistoryItems.map(({ source, job }) => source === "flow" ? (
              <article className="muse-job-row" key={`flow-${job.id}`}>
                <label className="muse-job-select" title={job.status === "cancelled" ? "Chọn job Flow đã dừng để xoá" : job.status === "completed" && job.result_url ? "Chọn ảnh Flow để tải hoặc xoá" : "Chỉ chọn được ảnh Flow đã hoàn tất hoặc job đã dừng"}>
                  <input
                    type="checkbox"
                    checked={selectedJobIds.includes(String(job.id))}
                    disabled={historyActionsBusy || !(job.status === "completed" && job.result_url) && job.status !== "cancelled"}
                    onChange={() => toggleMuseJobSelection(String(job.id))}
                    aria-label="Chọn ảnh Flow để tải hoặc xoá"
                  />
                </label>
                <div className="muse-job-icon"><ImageIcon size={16} /></div>
                <div className="muse-job-copy">
                  <div className="muse-job-meta">
                    <span>Ảnh Google Flow</span>
                    <span>{flowModelLabel(job.model)}</span>
                    {job.ratio ? <span>{job.ratio}</span> : null}
                    {job.account_email ? <span title={job.account_email}>Profile: {job.account_email}</span> : null}
                    {job.reference_mode ? <span>{job.reference_mode === "frames" ? "Frames" : "Ingredients/References"}</span> : null}
                    <span>{formatCreatedAt(job.created_at)}</span>
                  </div>
                  <p title={job.prompt}>{job.prompt}</p>
                  {job.error ? <small className="muse-job-error">{job.error}</small> : null}
                  {job.status === "completed" ? (
                    <FlowImagePreview
                      job={job}
                      onOpen={() => void showFlowImageJobInfo(job)}
                      onRecover={() => void recoverFlowImagePreview(job)}
                      recovering={recoveringFlowImageId === String(job.id)}
                      disabled={historyActionsBusy}
                    />
                  ) : null}
                </div>
                <div className="muse-job-side-actions">
                  {job.status !== "completed" ? (
                    <span
                      className={`muse-status muse-status-${job.status || "unknown"}${job.status === "failed" ? " muse-status-icon-only" : ""}`}
                      title={mediaStatus(job.status)}
                      role={job.status === "failed" ? "img" : undefined}
                      aria-label={mediaStatus(job.status)}
                    >
                      {ACTIVE_STATUSES.has(job.status) ? <LoaderCircle size={12} className="spin" /> : job.status === "failed" ? <CircleAlert size={12} /> : job.status === "cancelled" ? <PowerOff size={12} /> : <Play size={12} />}
                      {job.status !== "failed" ? mediaStatus(job.status) : null}
                    </span>
                  ) : null}
                  <div className="muse-job-actions">
                    {isAdmin && ACTIVE_STATUSES.has(job.status) ? (
                      <button
                        className="muse-action-icon muse-action-stop"
                        type="button"
                        onClick={() => void cancelFlowImageJob(job)}
                        disabled={historyActionsBusy}
                        aria-label="Dừng job ảnh Google Flow"
                        title="Dừng tạo và giữ job trong lịch sử"
                      >
                        {cancellingJobId === String(job.id) ? <LoaderCircle size={14} className="spin" /> : <PowerOff size={14} />}
                      </button>
                    ) : null}
                    <button
                      className="muse-action-icon"
                      type="button"
                      onClick={() => void showFlowImageJobInfo(job)}
                      disabled={historyActionsBusy}
                      aria-label="Xem thông tin job ảnh Google Flow"
                      title="Xem prompt, cấu hình, profile và ảnh tham chiếu"
                    >
                      {loadingJobInfoId === String(job.id) ? <LoaderCircle size={14} className="spin" /> : <Info size={14} />}
                    </button>
                    {getFlowImageDownloadUrl(job) ? (
                      <a className="muse-action-icon" href={getFlowImageDownloadUrl(job)} download={getFlowImagePath(job).startsWith("/videos/") ? getFlowImageFilename(job) : undefined} target="_blank" rel="noreferrer" aria-label="Tải ảnh Flow" title="Tải ảnh Flow">
                        <Download size={14} />
                      </a>
                    ) : null}
                    {!historyOnly && String(job.prompt || "").trim() ? (
                      <button
                        className="muse-action-icon"
                        type="button"
                        onClick={() => void loadSimilarFlowImageJob(job)}
                        disabled={historyActionsBusy}
                        aria-label="Tạo ảnh tương tự trên Google Flow"
                        title="Nạp prompt, cấu hình và ảnh tham chiếu vào form Flow"
                      >
                        {loadingSimilarJobId === String(job.id) ? <LoaderCircle size={14} className="spin" /> : <Sparkles size={14} />}
                      </button>
                    ) : null}
                    {RECREATABLE_STATUSES.has(job.status) && String(job.prompt || "").trim() ? (
                      <button
                        className="muse-action-icon"
                        type="button"
                        onClick={() => void retryFlowImageJob(job)}
                        disabled={historyActionsBusy}
                        aria-label="Tạo lại ảnh Google Flow"
                        title="Tạo job Flow mới với prompt và ảnh tham chiếu đã lưu"
                      >
                        {retryingJobId === String(job.id) ? <LoaderCircle size={14} className="spin" /> : <RotateCcw size={14} />}
                      </button>
                    ) : null}
                    {(job.status === "failed" || (job.status === "completed" && job.result_url)) ? (
                      <button
                        className="muse-action-icon muse-action-delete"
                        type="button"
                        onClick={() => void deleteFlowImageJob(job)}
                        disabled={historyActionsBusy}
                        aria-label={job.status === "failed" ? "Xoá job Flow lỗi" : "Xoá ảnh Google Flow"}
                        title={job.status === "failed" ? "Xoá job lỗi" : "Xoá kết quả"}
                      >
                        {deletingJobId === String(job.id) ? <LoaderCircle size={14} className="spin" /> : <Trash2 size={14} />}
                      </button>
                    ) : null}
                  </div>
                </div>
              </article>
            ) : (
              <article className="muse-job-row" key={job.id}>
                <label className="muse-job-select" title={job.status === "cancelled" && mediaType === "image" && !historyOnly ? "Chọn job đã dừng để xoá" : job.status === "completed" && job.result_url ? "Chọn để tải hoặc xoá kết quả" : "Chỉ chọn được kết quả đã hoàn tất hoặc job ảnh đã dừng"}>
                  <input
                    type="checkbox"
                    checked={selectedJobIds.includes(String(job.id))}
                    disabled={historyActionsBusy || !(job.status === "completed" && job.result_url) && !(job.status === "cancelled" && mediaType === "image" && !historyOnly)}
                    onChange={() => toggleMuseJobSelection(String(job.id))}
                    aria-label={`Chọn ${job.media_type === "video" ? "video" : "ảnh"} để tải hoặc xoá`}
                  />
                </label>
                <div className="muse-job-icon">{job.media_type === "video" ? <Video size={16} /> : <ImageIcon size={16} />}</div>
                <div className="muse-job-copy">
                  <div className="muse-job-meta">
                    <span>{job.media_type === "video" ? "Video Muse" : "Ảnh Muse"}</span>
                    {job.duration ? <span>{job.duration}s</span> : null}
                    {job.ratio ? <span>{job.ratio}</span> : null}
                    {Number(job.reference_count || 0) > 0 ? <span>{job.reference_count} ảnh tham chiếu</span> : null}
                    {job.account_email ? <span title={job.account_email}>Profile: {job.account_email}</span> : null}
                    {isAdmin && !historyOnly && mediaType === "image" ? <span title={job.owner_email || "Chưa xác định email người dùng"}>Người tạo: {job.owner_email || "Chưa xác định"}</span> : null}
                    {historyOnly ? <span title={job.owner_email || "Chưa xác định email người dùng"}>{job.owner_email || "Chưa xác định email"}</span> : null}
                    <span>{formatCreatedAt(job.created_at)}</span>
                  </div>
                  {singleJobView ? (
                    <div className="muse-job-prompt-detail">
                      <span>Prompt</span>
                      <p title={job.prompt}>{job.prompt}</p>
                    </div>
                  ) : <p title={job.prompt}>{job.prompt}</p>}
                  {historyOnly && String(job.prompt || "").trim() ? (
                    <div className="muse-job-create-actions">
                      <button
                        className="button button-secondary"
                        type="button"
                        onClick={() => void loadSimilarMuseJob(job)}
                        disabled={historyActionsBusy}
                        title="Nạp prompt, cấu hình và ảnh tham chiếu vào form để chỉnh sửa"
                      >
                        {loadingSimilarJobId === String(job.id) ? <LoaderCircle size={12} className="spin" /> : <Sparkles size={12} />}
                        Tạo tương tự
                      </button>
                      {RECREATABLE_STATUSES.has(job.status) && canRetryMuseJob(job) ? (
                        <button
                          className="button button-secondary"
                          type="button"
                          onClick={() => void retryMuseJob(job)}
                          disabled={historyActionsBusy}
                          title="Tạo job mới với prompt và cấu hình đã lưu"
                        >
                          {retryingJobId === String(job.id) ? <LoaderCircle size={12} className="spin" /> : <RotateCcw size={12} />}
                          Tạo lại
                        </button>
                      ) : null}
                    </div>
                  ) : null}
                  {isMuseVideoRefusal(job) ? (
                    <small className="muse-job-error" role="alert">
                      {job.error || "Muse từ chối tạo video."}
                      {!historyOnly ? " Chọn “Tạo tương tự” để sửa nội dung." : ""}
                    </small>
                  ) : job.error ? <small className="muse-job-error">{job.error}</small> : null}
                  {job.reused_from_task_id ? (
                    <small title={job.reused_from_task_id}>Dùng lại video từ tác vụ {job.reused_from_task_id.slice(5, 13)}</small>
                  ) : null}
                  {getMuseResultPath(job) ? (
                    <>
                      <div className={`muse-job-preview${job.media_type === "video" ? " muse-job-preview-video" : " muse-job-preview-image"}`}>
                        {job.media_type === "video" ? (
                          <video src={getMuseResultPath(job)} controls playsInline preload="metadata" aria-label="Preview video Muse" />
                        ) : (
                          <button
                            className="muse-job-preview-open"
                            type="button"
                            onClick={() => void showMuseJobInfo(job)}
                            aria-label="Xem chi tiết ảnh Muse"
                            title="Nhấn để xem ảnh và thông tin job"
                          >
                            <Image src={getMuseResultPath(job)} alt="Ảnh Muse đã tạo" width={1600} height={1200} unoptimized />
                          </button>
                        )}
                      </div>
                    </>
                  ) : null}
                  {job.media_type === "image" && job.status === "completed" && !getMuseResultPath(job) ? (
                    <div className="muse-job-preview muse-job-preview-empty">
                      <button
                        className="muse-job-preview-empty-button"
                        type="button"
                        onClick={() => void showMuseJobInfo(job)}
                        aria-label="Xem chi tiết job ảnh chưa có tệp kết quả"
                      >
                        <ImageIcon size={19} />
                        <strong>Chưa có tệp ảnh kết quả</strong>
                        <span>Nhấn để xem chi tiết job</span>
                      </button>
                    </div>
                  ) : null}
                  {job.media_type === "video" && !getMuseResultPath(job) ? (
                    <div className="muse-job-preview muse-job-preview-empty">
                      <div className="muse-job-preview-empty-button muse-job-preview-empty-message" role="status">
                        <Video size={19} />
                        <strong>{job.status === "failed" ? "Job chưa có video kết quả" : "Chưa có tệp video kết quả"}</strong>
                        <span>{job.status === "failed" ? "Job bị lỗi nên Gateway chưa có file để phát preview." : "Gateway chưa lưu tệp video kết quả."}</span>
                        {getMuseConversationUrl(job) ? (
                          <a className="button button-secondary muse-flow-preview-recover" href={getMuseConversationUrl(job)} target="_blank" rel="noreferrer">
                            <Link2 size={12} /> Mở URL chat Muse
                          </a>
                        ) : null}
                      </div>
                    </div>
                  ) : null}
                </div>
                <div className="muse-job-side-actions">
                  {job.status !== "completed" ? (
                    <span
                      className={`muse-status muse-status-${job.status || "unknown"}${job.status === "failed" ? " muse-status-icon-only" : ""}`}
                      title={mediaStatus(job.status)}
                      role={job.status === "failed" ? "img" : undefined}
                      aria-label={mediaStatus(job.status)}
                    >
                      {ACTIVE_STATUSES.has(job.status) ? <LoaderCircle size={12} className="spin" /> : job.status === "failed" ? <CircleAlert size={12} /> : job.status === "cancelled" ? <PowerOff size={12} /> : <Play size={12} />}
                      {job.status !== "failed" ? mediaStatus(job.status) : null}
                    </span>
                  ) : null}
                  <div className="muse-job-actions">
                    {getMuseConversationUrl(job) ? (
                      <a
                        className="muse-action-icon"
                        href={getMuseConversationUrl(job)}
                        target="_blank"
                        rel="noreferrer"
                        aria-label={`Mở URL chat Muse cho job ${job.media_type === "video" ? "video" : "ảnh"}`}
                        title="Mở hội thoại Muse"
                      ><Link2 size={14} /></a>
                    ) : null}
                    {ACTIVE_STATUSES.has(job.status) ? (
                      <button
                        className="muse-action-icon muse-action-stop"
                        type="button"
                        onClick={() => void cancelMuseJob(job)}
                        disabled={historyActionsBusy}
                        aria-label="Dừng tạo tác vụ Muse"
                        title="Dừng tạo và giữ job trong lịch sử"
                      >
                        {cancellingJobId === String(job.id) ? <LoaderCircle size={14} className="spin" /> : <PowerOff size={14} />}
                      </button>
                    ) : null}
                    <button
                      className="muse-action-icon"
                      type="button"
                      onClick={() => void showMuseJobInfo(job)}
                      aria-label={`Xem thông tin job ${job.media_type === "video" ? "video" : "ảnh"} Muse`}
                      title="Xem prompt, cấu hình, profile và ảnh tham chiếu"
                    >
                      {loadingJobInfoId === String(job.id) ? <LoaderCircle size={14} className="spin" /> : <Info size={14} />}
                    </button>
                    {getMuseResultPath(job) ? (
                      <a className="muse-action-icon" href={getMuseDownloadUrl(job)} download={getMuseResultFilename(job)} aria-label="Tải xuống" title="Tải xuống">
                        <Download size={14} />
                      </a>
                    ) : null}
                    {!historyOnly && String(job.prompt || "").trim() ? (
                      <button
                        className="muse-action-icon"
                        type="button"
                        onClick={() => void loadSimilarMuseJob(job)}
                        disabled={historyActionsBusy}
                        aria-label="Tạo tương tự"
                        title="Nạp prompt, cấu hình và ảnh tham chiếu vào form"
                      >
                        {loadingSimilarJobId === String(job.id) ? <LoaderCircle size={14} className="spin" /> : <Sparkles size={14} />}
                      </button>
                    ) : null}
                    {!historyOnly && RECREATABLE_STATUSES.has(job.status) && canRetryMuseJob(job) && String(job.prompt || "").trim() ? (
                      <button
                        className="muse-action-icon"
                        type="button"
                        onClick={() => void retryMuseJob(job)}
                        disabled={historyActionsBusy}
                        aria-label={`Tạo lại ${job.media_type === "video" ? "video" : "ảnh"} Muse`}
                        title="Tạo lại với prompt và cấu hình đã lưu"
                      >
                        {retryingJobId === String(job.id) ? <LoaderCircle size={14} className="spin" /> : <RotateCcw size={14} />}
                      </button>
                    ) : null}
                    {(job.status === "failed" || (job.status === "completed" && getMuseResultPath(job))) ? (
                      <button
                        className="muse-action-icon muse-action-delete"
                        type="button"
                        onClick={() => void deleteMuseJob(job)}
                        disabled={historyActionsBusy}
                        aria-label={job.status === "failed" ? "Xoá job lỗi" : `Xoá ${job.media_type === "video" ? "video" : "ảnh"} Muse`}
                        title={job.status === "failed" ? "Xoá job lỗi" : "Xoá kết quả"}
                      >
                        {deletingJobId === String(job.id) ? <LoaderCircle size={14} className="spin" /> : <Trash2 size={14} />}
                      </button>
                    ) : null}
                  </div>
                </div>
              </article>
            ))}
          </div>
        ) : historyLoadError ? (
          <div className="muse-empty" role="alert"><CircleAlert size={20} /><strong>Không tải được lịch sử</strong><span>{historyLoadError}</span></div>
        ) : !historyLoaded || loadingJobs ? (
          <div className="muse-empty" role="status"><LoaderCircle size={20} className="spin" /><strong>Đang tải lịch sử...</strong></div>
        ) : imageHistoryFiltersActive ? (
          <div className="muse-empty" role="status">
            <Filter size={20} />
            <strong>Không có kết quả phù hợp</strong>
            <span>Thử đổi nguồn, trạng thái hoặc từ khoá tìm kiếm.</span>
            <button className="button button-secondary" type="button" onClick={() => {
              setOwnerFilter("all");
              setHistoryProviderFilter("all");
              setHistoryStatusFilter("all");
              setHistorySearch("");
              setImageHistoryPage(0);
              setSelection({ mediaType, ids: [] });
            }}>Xoá bộ lọc</button>
          </div>
        ) : (
          <div className="muse-empty"><Sparkles size={20} /><strong>Chưa có tác vụ {mediaType === "image" ? "ảnh" : "video Muse"}</strong><span>{historyOnly ? "Video Muse đã gửi sẽ xuất hiện ở đây." : mediaType === "image" ? "Ảnh tạo trên Muse.ai hoặc Google Flow sẽ xuất hiện tại đây." : "Nhập prompt ở trang này rồi gửi yêu cầu đầu tiên."}</span></div>
        )}
        {!historyOnly && mediaType === "image" ? (
          <div className="queue-pagination" aria-label="Phân trang lịch sử tạo ảnh">
            <span>{!historyLoaded ? (historyLoadError ? "Chưa tải được lịch sử" : "Đang tải lịch sử...") : imageHistoryLegacy ? "Gateway đang dùng phiên bản cũ; khởi động lại sau khi các job hoàn tất để xem toàn bộ lịch sử." : imageHistoryTotal ? `Hiển thị ${imageHistoryPage * IMAGE_HISTORY_PAGE_SIZE + 1}–${Math.min((imageHistoryPage + 1) * IMAGE_HISTORY_PAGE_SIZE, imageHistoryTotal)} / ${imageHistoryTotal} ảnh` : "Chưa có ảnh"}</span>
            <div className="queue-pagination-controls">
              <button className="button button-secondary" type="button" disabled={loadingJobs || imageHistoryPage === 0} onClick={() => { setSelection({ mediaType: "image", ids: [] }); setImageHistoryPage((page) => Math.max(0, page - 1)); }}>Trang trước</button>
              <strong>Trang {imageHistoryPage + 1} / {Math.max(1, Math.ceil(imageHistoryTotal / IMAGE_HISTORY_PAGE_SIZE))}</strong>
              <button className="button button-secondary" type="button" disabled={loadingJobs || (imageHistoryPage + 1) * IMAGE_HISTORY_PAGE_SIZE >= imageHistoryTotal} onClick={() => { setSelection({ mediaType: "image", ids: [] }); setImageHistoryPage((page) => page + 1); }}>Trang sau</button>
            </div>
          </div>
        ) : null}
      </div> : null}

      {renderMuseJobInfoModal()}

      {referenceLibraryOpen && typeof document !== "undefined" ? createPortal(
        <div
          className="media-modal-backdrop"
          role="presentation"
          onClick={(event) => {
            if (event.target === event.currentTarget) setReferenceLibraryOpen(false);
          }}
        >
          <section
            className="media-picker media-picker-modal"
            role="dialog"
            aria-modal="true"
            aria-labelledby="muse-reference-library-title"
          >
            <div className="media-modal-header">
              <div>
                <div className="panel-kicker">MAIVIDEO MEDIA</div>
                <h3 id="muse-reference-library-title">Thư viện ảnh tham chiếu</h3>
                <span>Chọn ảnh muốn dùng làm tham chiếu cho Muse.ai.</span>
              </div>
              <div className="media-modal-header-actions">
                <button
                  type="button"
                  className="button button-primary media-add-selected-button"
                  onClick={addReferenceLibrarySelection}
                  disabled={!referenceLibrarySelectedIds.length || referenceLibraryLoading}
                >
                  <CheckCircle2 size={13} /> Thêm ảnh đã chọn ({referenceLibrarySelectedIds.length})
                </button>
                <span className="media-modal-reference-status">
                  <ImagePlus size={12} /> Còn {Math.max(0, 30 - uniqueReferenceImageList.length)} chỗ
                </span>
                <button
                  type="button"
                  className="icon-button media-modal-close"
                  onClick={() => setReferenceLibraryOpen(false)}
                  aria-label="Đóng thư viện"
                >
                  <X size={16} />
                </button>
              </div>
            </div>
            <div className="media-picker-content">
              <div className="media-picker-toolbar">
                <label className="media-search-wrap">
                  <ImageIcon size={14} />
                  <input
                    className="media-search"
                    value={referenceLibrarySearch}
                    onChange={(event) => setReferenceLibrarySearch(event.target.value)}
                    placeholder="Tìm theo tên ảnh..."
                    aria-label="Tìm ảnh trong thư viện MaiVideo"
                  />
                </label>
                <button
                  type="button"
                  className="icon-button"
                  onClick={() => void loadReferenceLibrary()}
                  disabled={referenceLibraryLoading}
                  aria-label="Tải lại thư viện"
                >
                  <RefreshCw size={14} className={referenceLibraryLoading ? "spin" : ""} />
                </button>
              </div>
              {referenceLibraryError ? (
                <div className="media-picker-message media-picker-error"><CircleAlert size={14} /><span>{referenceLibraryError}</span></div>
              ) : null}
              {referenceLibraryLoading ? (
                <div className="media-empty"><LoaderCircle size={20} className="spin" /><span>Đang đọc thư viện ảnh MaiVideo...</span></div>
              ) : filteredReferenceLibraryImages.length ? (
                <div className="media-picker-grid">
                  {filteredReferenceLibraryImages.map((item) => {
                    const id = mediaLibraryItemId(item);
                    const name = mediaLibraryItemName(item);
                    const url = String(item.publicUrl || item.public_url || item.file_url || "").trim();
                    const selected = referenceLibrarySelectedIds.includes(id);
                    const alreadyAdded = uniqueReferenceImageList.some((reference) => reference.url === url);
                    return (
                      <div className="media-item-shell" key={id}>
                        <div className={`media-item${selected ? " media-item-selected" : ""}`}>
                          <button
                            type="button"
                            className="media-thumb-button"
                            onClick={() => toggleReferenceLibraryImage(item)}
                            disabled={alreadyAdded || !url}
                            aria-pressed={selected || alreadyAdded}
                            aria-label={`${alreadyAdded ? "Đã thêm" : selected ? "Bỏ chọn" : "Chọn"} ${name} làm ảnh tham chiếu`}
                          >
                            <Image
                              className="media-thumb"
                              src={String(item.previewUrl || item.thumbnail || "")}
                              alt={name}
                              width={240}
                              height={180}
                              unoptimized
                              loading="lazy"
                            />
                          </button>
                          {selected || alreadyAdded ? (
                            <span className="media-reference-badge">
                              <CheckCircle2 size={11} /> {alreadyAdded ? "Đã thêm" : "Đã chọn"}
                            </span>
                          ) : null}
                          <div className="media-item-copy">
                            <strong>{name}</strong>
                            <small>{item.width && item.height ? `${item.width} × ${item.height}` : item.file_name || "Ảnh MaiVideo"}</small>
                          </div>
                        </div>
                      </div>
                    );
                  })}
                </div>
              ) : (
                <div className="media-empty">
                  <ImageIcon size={20} />
                  <strong>{referenceLibraryImages.length ? "Không tìm thấy ảnh phù hợp" : "Thư viện chưa có ảnh"}</strong>
                  <span>{referenceLibraryImages.length ? "Thử tìm với tên khác." : "Tải ảnh lên thư viện MaiVideo rồi chọn tại đây."}</span>
                </div>
              )}
            </div>
          </section>
        </div>,
        document.body
      ) : null}

    </section>
  );
}

