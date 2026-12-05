import { handleMuseSubmission } from "@/lib/muse-submission";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

export async function POST(request) {
  return handleMuseSubmission(request, { single: true });
}
