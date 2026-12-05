import crypto from "node:crypto";
import fs from "node:fs/promises";
import path from "node:path";
import { appConfig } from "@/lib/config";

const STORE_DIRECTORY = path.join(process.cwd(), "dola-render-gateway", "user_secrets");
const STORE_PURPOSE = "dola-user-maivideo-image-api-key-v1";

function normalizeOwnerId(ownerId) {
  const normalized = String(ownerId || "").trim().toLowerCase();
  if (!/^[a-f0-9]{64}$/.test(normalized)) {
    throw new Error("Không xác định được tài khoản để truy cập API key MaiVideo.");
  }
  return normalized;
}

function encryptionSecret() {
  return String(
    process.env.DOLA_USER_SETTINGS_SECRET
      || process.env.DOLA_TASK_OWNER_SECRET
      || appConfig.gatewayAdminKey
      || ""
  ).trim();
}

function encryptionKey() {
  const secret = encryptionSecret();
  if (!secret) {
    throw new Error("Cần cấu hình DOLA_TASK_OWNER_SECRET hoặc DOLA_USER_SETTINGS_SECRET để mã hóa API key riêng.");
  }
  return crypto.createHmac("sha256", secret).update(STORE_PURPOSE).digest();
}

function recordPath(ownerId) {
  return path.join(STORE_DIRECTORY, ownerId + ".json");
}

function maskApiKey(apiKey) {
  const value = String(apiKey || "");
  if (!value) return "";
  if (value.length <= 8) return "•".repeat(value.length);
  return value.slice(0, 4) + "••••••" + value.slice(-4);
}

async function readEncryptedRecord(ownerId) {
  const filePath = recordPath(ownerId);
  let raw;
  try {
    raw = await fs.readFile(filePath, "utf8");
  } catch (error) {
    if (error?.code === "ENOENT") return null;
    throw new Error("Không đọc được API key MaiVideo đã lưu.");
  }

  let record;
  try {
    record = JSON.parse(raw);
  } catch {
    throw new Error("Dữ liệu API key MaiVideo đã lưu không hợp lệ.");
  }
  if (record?.version !== 1 || !record.iv || !record.tag || !record.ciphertext) {
    throw new Error("Dữ liệu API key MaiVideo đã lưu không hợp lệ.");
  }

  try {
    const decipher = crypto.createDecipheriv(
      "aes-256-gcm",
      encryptionKey(),
      Buffer.from(record.iv, "base64")
    );
    decipher.setAAD(Buffer.from(ownerId, "utf8"));
    decipher.setAuthTag(Buffer.from(record.tag, "base64"));
    const plaintext = Buffer.concat([
      decipher.update(Buffer.from(record.ciphertext, "base64")),
      decipher.final()
    ]);
    return plaintext.toString("utf8");
  } catch {
    throw new Error("Không thể giải mã API key MaiVideo đã lưu. Hãy kiểm tra secret mã hóa của Studio.");
  }
}

async function writeEncryptedRecord(ownerId, apiKey) {
  await fs.mkdir(STORE_DIRECTORY, { recursive: true, mode: 0o700 });
  await fs.chmod(STORE_DIRECTORY, 0o700).catch(() => {});

  const iv = crypto.randomBytes(12);
  const cipher = crypto.createCipheriv("aes-256-gcm", encryptionKey(), iv);
  cipher.setAAD(Buffer.from(ownerId, "utf8"));
  const ciphertext = Buffer.concat([
    cipher.update(Buffer.from(apiKey, "utf8")),
    cipher.final()
  ]);
  const record = {
    version: 1,
    iv: iv.toString("base64"),
    tag: cipher.getAuthTag().toString("base64"),
    ciphertext: ciphertext.toString("base64")
  };
  const destination = recordPath(ownerId);
  const temporary = path.join(
    STORE_DIRECTORY,
    "." + ownerId + "." + process.pid + "." + crypto.randomBytes(6).toString("hex") + ".tmp"
  );
  try {
    await fs.writeFile(temporary, JSON.stringify(record), { flag: "wx", mode: 0o600 });
    await fs.rename(temporary, destination);
    await fs.chmod(destination, 0o600).catch(() => {});
  } finally {
    await fs.rm(temporary, { force: true }).catch(() => {});
  }
}

export async function getUserMaiVideoImageApiKey(ownerId) {
  const normalizedOwnerId = normalizeOwnerId(ownerId);
  return await readEncryptedRecord(normalizedOwnerId) || "";
}

export async function getUserMaiVideoImageApiKeyStatus(ownerId) {
  const apiKey = await getUserMaiVideoImageApiKey(ownerId);
  return { configured: Boolean(apiKey), masked_key: maskApiKey(apiKey) };
}

export async function saveUserMaiVideoImageApiKey(ownerId, value) {
  const normalizedOwnerId = normalizeOwnerId(ownerId);
  const apiKey = String(value || "").trim();
  if (!apiKey || apiKey.length > 512) {
    throw new Error("API key cần có từ 1 đến 512 ký tự.");
  }
  await writeEncryptedRecord(normalizedOwnerId, apiKey);
  return { configured: true, masked_key: maskApiKey(apiKey) };
}

export async function deleteUserMaiVideoImageApiKey(ownerId) {
  const normalizedOwnerId = normalizeOwnerId(ownerId);
  try {
    await fs.unlink(recordPath(normalizedOwnerId));
  } catch (error) {
    if (error?.code !== "ENOENT") throw new Error("Không thể xóa API key MaiVideo đã lưu.");
  }
}
