import { task, logger } from "@trigger.dev/sdk/v3";
import { python } from "@trigger.dev/python";
import { readFile } from "node:fs/promises";
import path from "node:path";
import os from "node:os";
import { createAdminClient } from "@/lib/supabase/admin";
import { getToolsetForUser } from "@/lib/composio";
import { checkAgentIntegrations, formatIssues } from "@/lib/integration-health";

export interface LogoScraperPayload {
  agentId: string;
  userId: string;
  runId: string | null;
}

interface LogoResult {
  name: string;
  image_url?: string;
  thumb_url?: string;
  page_url?: string;
  alt?: string;
  raster_path?: string;
  svg_path?: string;
  drive_link?: string;
  drive_error?: string;
  error?: string;
}

const SCRIPT_PATH = "./trigger/python/logo_scraper.py";
const MAX_LOGOS = 20;

export const logoScraperTask = task({
  id: "logo-scraper-run",
  maxDuration: 600,

  run: async (payload: LogoScraperPayload) => {
    const { agentId, userId, runId } = payload;
    const supabase = createAdminClient();

    logger.log("Logo scraper run started", { agentId, userId, runId });

    const { data: agent, error: agentError } = await supabase
      .from("agents")
      .select("*")
      .eq("id", agentId)
      .single();

    if (agentError || !agent) {
      throw new Error(`Agent ${agentId} not found`);
    }

    // Require GOOGLEDRIVE to be connected — otherwise we'd scrape + vectorize
    // but have nowhere to put the output, which is confusing UX.
    const health = await checkAgentIntegrations(agentId, userId, ["GOOGLEDRIVE"]);
    if (!health.healthy) {
      const errorMsg = `Cannot run Logo Scraper: ${formatIssues(health.issues)}. Connect Google Drive in Settings → Integrations.`;
      logger.error("Aborting — Drive not connected", { issues: health.issues });
      if (runId) {
        await supabase
          .from("agent_runs")
          .update({ completed_at: new Date().toISOString(), error: errorMsg })
          .eq("id", runId);
      }
      return { summary: errorMsg, driveLinks: [] as string[], failures: 0 };
    }

    // Each run gets its own tmp dir so concurrent runs don't trample each
    // other's results.json. The bundled code dir in a Trigger.dev production
    // image is read-only, so writes must go somewhere under /tmp or similar.
    const outputDir = await createTempDir();
    logger.log("Scraper output dir", { outputDir });

    // 1. Run the Python script. Stdout/stderr get logged after it exits.
    const pythonResult = await python.runScript(
      SCRIPT_PATH,
      ["--max-logos", String(MAX_LOGOS)],
      { env: { LOGO_SCRAPER_OUTPUT_DIR: outputDir } }
    );

    if (pythonResult.stdout) {
      logger.log("logo_scraper.py stdout", { output: pythonResult.stdout.slice(-4000) });
    }
    if (pythonResult.stderr) {
      // The script uses Python's logging module which writes INFO to stderr —
      // this is the normal progress output, not an error.
      logger.log("logo_scraper.py stderr", { output: pythonResult.stderr.slice(-4000) });
    }
    if (pythonResult.exitCode !== 0) {
      const errorMsg = `logo_scraper.py exited with code ${pythonResult.exitCode}`;
      logger.error(errorMsg, { stderr: pythonResult.stderr?.slice(-2000) });
      if (runId) {
        await supabase
          .from("agent_runs")
          .update({ completed_at: new Date().toISOString(), error: errorMsg })
          .eq("id", runId);
      }
      return { summary: errorMsg, driveLinks: [] as string[], failures: 0 };
    }

    // 2. Parse results.json
    const resultsPath = path.join(outputDir, "results.json");
    let results: LogoResult[] = [];
    try {
      const raw = await readFile(resultsPath, "utf-8");
      results = JSON.parse(raw) as LogoResult[];
    } catch (err) {
      const errorMsg = `Could not read ${resultsPath}: ${String(err)}`;
      logger.error(errorMsg);
      if (runId) {
        await supabase
          .from("agent_runs")
          .update({ completed_at: new Date().toISOString(), error: errorMsg })
          .eq("id", runId);
      }
      return { summary: errorMsg, driveLinks: [] as string[], failures: 0 };
    }

    logger.log(`Python finished — ${results.length} logos in results`);

    // 3. Upload each vectorized SVG to Google Drive via Composio.
    // SVG is XML text, so GOOGLEDRIVE_CREATE_FILE_FROM_TEXT is the right action
    // for this connector — no binary file path serialization needed.
    const toolset = getToolsetForUser(userId);
    const uploadAction = "GOOGLEDRIVE_CREATE_FILE_FROM_TEXT";
    logger.log("Using upload action", { action: uploadAction });

    // Find or create a "Logo Scraper" folder so all runs land in one place
    // instead of cluttering the Drive root.
    const folderId = await findOrCreateFolder(toolset, userId, "Logo Scraper");
    logger.log("Using Drive folder", { folderId });

    const driveLinks: string[] = [];
    let uploaded = 0;
    let failed = 0;

    for (const logo of results) {
      if (!logo.svg_path) {
        // Python couldn't vectorize this one — surface the error but keep going.
        logger.warn("Skipping logo without svg_path", { name: logo.name, error: logo.error });
        failed++;
        continue;
      }

      try {
        const svgText = await readFile(logo.svg_path, "utf-8");
        const uploadResult = await toolset.executeAction({
          action: uploadAction,
          params: {
            file_name: `${logo.name}.svg`,
            text_content: svgText,
            text: svgText,
            content: svgText,
            mime_type: "image/svg+xml",
            // Pass every known folder-param name so we're tolerant of schema drift.
            ...(folderId
              ? {
                  folder_id: folderId,
                  parent_id: folderId,
                  parent_folder_id: folderId,
                  parents: [folderId],
                }
              : {}),
          },
          entityId: userId,
        });

        const link = extractDriveLink(uploadResult);
        if (link) {
          driveLinks.push(link);
          uploaded++;
          logger.log("Uploaded logo to Drive", { name: logo.name, link });
        } else {
          logger.warn("Upload returned no link", {
            name: logo.name,
            response: JSON.stringify(uploadResult).slice(0, 500),
          });
          failed++;
        }
      } catch (err) {
        logger.error("Drive upload failed", { name: logo.name, error: String(err) });
        failed++;
      }
    }

    const summary =
      `Scraped ${results.length} logo${results.length !== 1 ? "s" : ""}, ` +
      `uploaded ${uploaded} to Google Drive` +
      (failed > 0 ? `, ${failed} failed.` : ".");
    logger.log("Logo scraper run complete", { summary, uploaded, failed });

    if (runId) {
      await supabase
        .from("agent_runs")
        .update({
          completed_at: new Date().toISOString(),
          result: { summary, drive_links: driveLinks },
          escalations_created: 0,
        })
        .eq("id", runId);
    }

    // Mirror the agent stats update used by agent-run.ts so the dashboard
    // counters stay consistent across task types.
    const prevTotal: number = agent.total_actions ?? 0;
    const prevRate: number = agent.success_rate ?? 100;
    const newTotal = prevTotal + 1;
    const runSuccess = uploaded > 0 ? 100 : 0;
    const newRate = Math.round((prevRate * prevTotal + runSuccess) / newTotal);

    await supabase
      .from("agents")
      .update({
        last_active: new Date().toISOString(),
        total_actions: newTotal,
        tasks_today: (agent.tasks_today ?? 0) + 1,
        success_rate: Math.min(100, Math.max(0, newRate)),
      })
      .eq("id", agentId);

    return { summary, driveLinks, failures: failed };
  },
});

// ─── helpers ──────────────────────────────────────────────────────────────────

async function createTempDir(): Promise<string> {
  const { mkdtemp } = await import("node:fs/promises");
  return mkdtemp(path.join(os.tmpdir(), "logo-scraper-"));
}

/**
 * Look up a Drive folder by name, create it if it doesn't exist, return its ID.
 * Returns null on any failure so the caller can fall back to the Drive root.
 */
async function findOrCreateFolder(
  toolset: ReturnType<typeof getToolsetForUser>,
  userId: string,
  name: string
): Promise<string | null> {
  try {
    const findResult = await toolset.executeAction({
      action: "GOOGLEDRIVE_FIND_FOLDER",
      params: { folder_name: name, name, query: name },
      entityId: userId,
    });
    const existing = extractFolderId(findResult);
    if (existing) {
      logger.log("Found existing Drive folder", { name, id: existing });
      return existing;
    }
  } catch (err) {
    logger.warn("GOOGLEDRIVE_FIND_FOLDER failed — will try to create", { error: String(err) });
  }

  try {
    const createResult = await toolset.executeAction({
      action: "GOOGLEDRIVE_CREATE_FOLDER",
      params: { folder_name: name, name, title: name },
      entityId: userId,
    });
    const created = extractFolderId(createResult);
    if (created) {
      logger.log("Created Drive folder", { name, id: created });
      return created;
    }
    logger.warn("CREATE_FOLDER returned no id", {
      response: JSON.stringify(createResult).slice(0, 500),
    });
  } catch (err) {
    logger.error("GOOGLEDRIVE_CREATE_FOLDER failed", { error: String(err) });
  }
  return null;
}

/**
 * Pull a folder id out of a Composio find/create response. Handles both the
 * "single object" and "list of matches" shapes.
 */
function extractFolderId(result: unknown): string | null {
  if (!result || typeof result !== "object") return null;
  const r = result as Record<string, unknown>;
  const data = (r.data ?? r.response_data ?? r.response ?? r) as Record<string, unknown>;

  const directId = data.id ?? data.folder_id ?? data.folderId;
  if (typeof directId === "string" && directId.length > 0) return directId;

  const list = (data.files ?? data.folders ?? data.results ?? data.items) as unknown;
  if (Array.isArray(list) && list.length > 0) {
    const first = list[0] as Record<string, unknown>;
    const id = first.id ?? first.folder_id ?? first.folderId;
    if (typeof id === "string" && id.length > 0) return id;
  }
  return null;
}

/**
 * Pull a Drive file URL out of whatever shape Composio returned. The action
 * response shape varies between Composio versions — try every key we've seen.
 */
function extractDriveLink(result: unknown): string | null {
  if (!result || typeof result !== "object") return null;
  const r = result as Record<string, unknown>;
  const data = (r.data ?? r.response_data ?? r.response ?? r) as Record<string, unknown>;

  const candidates = [
    data.webViewLink,
    data.web_view_link,
    data.webContentLink,
    data.fileUrl,
    data.file_url,
    data.url,
    data.link,
  ];
  for (const c of candidates) {
    if (typeof c === "string" && c.startsWith("http")) return c;
  }
  // If Composio only returned a file ID, construct a Drive view URL from it.
  const id = data.id ?? data.fileId ?? data.file_id;
  if (typeof id === "string" && id.length > 0) {
    return `https://drive.google.com/file/d/${id}/view`;
  }
  return null;
}
