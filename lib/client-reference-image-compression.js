const REFERENCE_QUALITY = 0.84;
const MUSE_JPEG_QUALITY = 0.98;
const FLOW_PNG_JPEG_QUALITY = 0.98;
export const CLIENT_MAX_RAW_INPUT_BYTES = 100 * 1024 * 1024;
export const CLIENT_MIN_SHORT_EDGE_PX = 300;
export const CLIENT_MAX_EDGE_PX = 6000;

export const CLIENT_IMAGE_COMPRESSION_PROFILES = {
  flow: {
    perImageMaxBytes: 2_000_000,
  },
  muse: {
    singleMaxEdge: 1536,
    multiMaxEdge: 1280,
    multiThreshold: 4,
    perImageMaxBytes: 480 * 1024,
    batchMaxBytes: 4500 * 1024,
    tiers: [1536, 1280, 1024, 896, 768, 640, 512, 448].map((maxEdge) => ({
      maxEdge, quality: MUSE_JPEG_QUALITY,
    })),
  },
};

export function resolveEffectiveMaxEdge(width, height, requestedMaxEdge) {
  const safeW = Math.max(1, Number(width) || 1);
  const safeH = Math.max(1, Number(height) || 1);
  const srcLong = Math.max(safeW, safeH);
  const srcShort = Math.min(safeW, safeH);
  const boundedRequest = Math.max(1, Math.min(Number(requestedMaxEdge) || srcLong, CLIENT_MAX_EDGE_PX));
  if (safeW >= CLIENT_MIN_SHORT_EDGE_PX && safeH >= CLIENT_MIN_SHORT_EDGE_PX) {
    const minAllowedMaxEdge = Math.ceil((srcLong / srcShort) * CLIENT_MIN_SHORT_EDGE_PX);
    return Math.min(srcLong, CLIENT_MAX_EDGE_PX, Math.max(boundedRequest, minAllowedMaxEdge));
  }
  return Math.min(srcLong, boundedRequest);
}

export function resolveCompressionPlan(profileName, fileCount = 1) {
  const key = String(profileName || "").trim().toLowerCase() === "flow" ? "flow" : "muse";
  const profile = CLIENT_IMAGE_COMPRESSION_PROFILES[key];
  if (key === "flow") return { profileKey: key, ...profile };
  const count = Math.max(1, Number(fileCount) || 1);
  const initialMaxEdge = profile.multiThreshold != null && count >= profile.multiThreshold ? profile.multiMaxEdge : profile.singleMaxEdge;
  const tiers = profile.tiers.filter((tier) => tier.maxEdge <= initialMaxEdge);
  return {
    profileKey: key,
    ...profile,
    initialMaxEdge,
    tiers: tiers.length ? tiers : profile.tiers.slice(-1),
  };
}

export function buildCompressedFileName(originalName, extension = ".jpg") {
  const raw = String(originalName || "").trim().normalize("NFC");
  const safeExt = extension.startsWith(".") ? extension : `.${extension}`;
  if (!raw) return `reference-image${safeExt}`;
  const lastDot = raw.lastIndexOf(".");
  const stem = lastDot > 0 ? raw.slice(0, lastDot) : raw;
  const cleanStem = stem.trim() || "reference-image";
  return `${cleanStem}${safeExt}`;
}

export function shouldSkipClientCompression(file) {
  if (!file) return true;
  const type = String(file.type || "").trim().toLowerCase();
  const name = String(file.name || "").trim().toLowerCase();
  if (type === "image/gif" || name.endsWith(".gif")) return true;
  if (type && !type.startsWith("image/")) return true;
  return false;
}

function isCompactMime(file) {
  const type = String(file?.type || "").trim().toLowerCase();
  return type === "image/jpeg" || type === "image/jpg" || type === "image/webp";
}

async function decodeImageSource(file) {
  if (typeof createImageBitmap === "function") {
    try {
      const bitmap = await createImageBitmap(file);
      return {
        source: bitmap,
        width: bitmap.width,
        height: bitmap.height,
        close: () => bitmap.close?.(),
      };
    } catch {
      // Fall back to HTMLImageElement decoding below.
    }
  }
  if (typeof Image === "undefined" || typeof URL === "undefined") {
    throw new Error("Trình duyệt không hỗ trợ giải mã ảnh");
  }
  const objectUrl = URL.createObjectURL(file);
  try {
    const img = await new Promise((resolve, reject) => {
      const element = new Image();
      element.onload = () => resolve(element);
      element.onerror = () => reject(new Error("Không thể đọc dữ liệu ảnh"));
      element.src = objectUrl;
    });
    return {
      source: img,
      width: img.naturalWidth || img.width,
      height: img.naturalHeight || img.height,
      close: () => URL.revokeObjectURL(objectUrl),
    };
  } catch (error) {
    URL.revokeObjectURL(objectUrl);
    throw error;
  }
}

function canvasToJpegBlob(source, srcW, srcH, maxEdge, quality) {
  const longest = Math.max(srcW, srcH, 1);
  const scale = longest > maxEdge ? maxEdge / longest : 1;
  const targetW = Math.max(1, Math.round(srcW * scale));
  const targetH = Math.max(1, Math.round(srcH * scale));
  const canvas = document.createElement("canvas");
  canvas.width = targetW;
  canvas.height = targetH;
  const ctx = canvas.getContext("2d");
  if (!ctx) return Promise.resolve(null);
  ctx.fillStyle = "#ffffff";
  ctx.fillRect(0, 0, targetW, targetH);
  ctx.imageSmoothingEnabled = true;
  ctx.imageSmoothingQuality = "high";
  ctx.drawImage(source, 0, 0, targetW, targetH);
  return new Promise((resolve) => {
    canvas.toBlob((blob) => resolve(blob), "image/jpeg", quality);
  });
}

async function prepareFlowFile(file, limit) {
  if (isCompactMime(file) && file.size <= limit) return { file, wasCompressed: false };
  const isPng = file.type?.toLowerCase() === "image/png" || /[.]png$/i.test(file.name);
  const quality = isPng ? FLOW_PNG_JPEG_QUALITY : REFERENCE_QUALITY;
  const decoded = await decodeImageSource(file);
  try {
    const { source, width, height } = decoded;
    let edge = Math.max(width, height);
    while (true) {
      const blob = await canvasToJpegBlob(source, width, height, edge, quality);
      if (!blob) throw new Error("Không thể chuyển ảnh sang JPG");
      if (blob.size <= limit || edge <= 1) {
        return {
          file: new File([blob], buildCompressedFileName(file.name, ".jpg"), {
            type: "image/jpeg", lastModified: file.lastModified || Date.now(),
          }),
          wasCompressed: true,
        };
      }
      edge = Math.max(1, Math.floor(edge * Math.sqrt(limit / blob.size) * 0.97));
    }
  } finally {
    decoded.close?.();
  }
}

async function compressSingleFileAtTiers(file, plan) {
  const decoded = await decodeImageSource(file);
  try {
    const srcW = Math.max(1, Number(decoded.width) || 1);
    const srcH = Math.max(1, Number(decoded.height) || 1);
    const effectiveInitialEdge = resolveEffectiveMaxEdge(srcW, srcH, plan.initialMaxEdge);
    const compactInput = /^image\/jpe?g$/i.test(file.type || "");
    const fitsInitialDims = Math.max(srcW, srcH) <= effectiveInitialEdge;

    if (compactInput && fitsInitialDims && Number(file.size || 0) <= plan.perImageMaxBytes) {
      return {
        file,
        decodedWidth: srcW,
        decodedHeight: srcH,
        effectiveInitialEdge,
        tierIndex: -1,
        wasCompressed: false,
      };
    }

    const tierList = [
      ...(effectiveInitialEdge > plan.tiers[0].maxEdge
        ? [{ maxEdge: effectiveInitialEdge, quality: plan.tiers[0].quality }]
        : []),
      ...plan.tiers,
    ];

    let bestBlob = null;
    let bestTierIndex = 0;
    for (let index = 0; index < tierList.length; index += 1) {
      const tier = tierList[index];
      const maxEdge = Math.min(effectiveInitialEdge, tier.maxEdge);
      const blob = await canvasToJpegBlob(decoded.source, srcW, srcH, maxEdge, tier.quality);
      if (!blob) continue;
      if (!bestBlob || blob.size < bestBlob.size) {
        bestBlob = blob;
        bestTierIndex = index;
      }
      if (blob.size <= plan.perImageMaxBytes) {
        bestBlob = blob;
        bestTierIndex = index;
        break;
      }
    }

    if (!bestBlob) {
      return {
        file,
        decodedWidth: srcW,
        decodedHeight: srcH,
        effectiveInitialEdge,
        tierIndex: -1,
        wasCompressed: false,
      };
    }

    if (compactInput && fitsInitialDims && bestBlob.size >= Number(file.size || 0)) {
      return {
        file,
        decodedWidth: srcW,
        decodedHeight: srcH,
        effectiveInitialEdge,
        tierIndex: -1,
        wasCompressed: false,
      };
    }

    const compressedFile = new File(
      [bestBlob],
      buildCompressedFileName(file.name, ".jpg"),
      { type: "image/jpeg", lastModified: file.lastModified || Date.now() },
    );
    return {
      file: compressedFile,
      decodedWidth: srcW,
      decodedHeight: srcH,
      effectiveInitialEdge,
      tierIndex: bestTierIndex,
      wasCompressed: true,
    };
  } finally {
    decoded.close?.();
  }
}

export async function compressReferenceImageFiles(files, profileName, options = {}) {
  const inputFiles = Array.from(files || []).filter(Boolean);
  if (!inputFiles.length) {
    return { files: [], compressedCount: 0, originalBytes: 0, compressedBytes: 0 };
  }

  const originalBytes = inputFiles.reduce((sum, file) => sum + Number(file?.size || 0), 0);
  if (typeof document === "undefined" || typeof File === "undefined") {
    return {
      files: inputFiles,
      compressedCount: 0,
      originalBytes,
      compressedBytes: originalBytes,
    };
  }

  const existingCount = Math.max(0, Number(options?.existingCount) || 0);
  const plan = resolveCompressionPlan(profileName, existingCount + inputFiles.length);

  async function prepare(file) {
    if (shouldSkipClientCompression(file)) return { file, wasCompressed: false, skipped: true };
    try {
      return plan.profileKey === "flow"
        ? await prepareFlowFile(file, plan.perImageMaxBytes)
        : await compressSingleFileAtTiers(file, plan);
    } catch {
      // The Gateway can still process originals that exceed browser canvas limits.
      return { file, wasCompressed: false, skipped: true };
    }
  }

  // Avoid holding multiple full-resolution Flow canvases in memory.
  const entries = [];
  if (plan.profileKey === "flow") {
    for (const file of inputFiles) entries.push(await prepare(file));
  } else {
    entries.push(...await Promise.all(inputFiles.map(prepare)));
  }

  let totalBytes = entries.reduce((sum, entry) => sum + Number(entry.file?.size || 0), 0);
  if (plan.batchMaxBytes != null && totalBytes > plan.batchMaxBytes) {
    const batchTiers = [1024, 896, 768, 640, 512, 448, 384, 320, 288].map((maxEdge) => ({
      maxEdge, quality: MUSE_JPEG_QUALITY,
    }));
    for (const tier of batchTiers) {
      if (totalBytes <= plan.batchMaxBytes) break;
      for (let idx = 0; idx < entries.length; idx += 1) {
        if (totalBytes <= plan.batchMaxBytes) break;
        const entry = entries[idx];
        if (entry.skipped) continue;
        try {
          const decoded = await decodeImageSource(inputFiles[idx]);
          try {
            const maxEdge = Math.min(
              entry.effectiveInitialEdge || plan.initialMaxEdge,
              tier.maxEdge,
            );
            const blob = await canvasToJpegBlob(
              decoded.source,
              decoded.width,
              decoded.height,
              maxEdge,
              tier.quality,
            );
            if (blob && blob.size < Number(entry.file?.size || 0)) {
              entry.file = new File(
                [blob],
                buildCompressedFileName(inputFiles[idx].name, ".jpg"),
                { type: "image/jpeg", lastModified: inputFiles[idx].lastModified || Date.now() },
              );
              entry.wasCompressed = true;
              totalBytes = entries.reduce((sum, item) => sum + Number(item.file?.size || 0), 0);
            }
          } finally {
            decoded.close?.();
          }
        } catch {
          // Keep existing entry if re-decode fails.
        }
      }
    }
  }

  const preparedFiles = entries.map((entry) => entry.file);
  const compressedBytes = preparedFiles.reduce((sum, file) => sum + Number(file?.size || 0), 0);
  const compressedCount = entries.filter((entry) => entry.wasCompressed).length;
  return {
    files: preparedFiles,
    compressedCount,
    originalBytes,
    compressedBytes,
  };
}
