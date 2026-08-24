/** Express router mounted by the sample application's Node server. */

import express from "express";

import { DraftService } from "../services/draftService";

export const router = express.Router();

const service = new DraftService("http://internal");

router.get("/drafts", async (_req, res) => {
  const drafts = await service.listDrafts();
  res.json(drafts);
});

router.post("/drafts/quote", async (req, res) => {
  const price = await service.quote(req.body);
  res.json({ price });
});

router.delete("/drafts/:id", (req, res) => {
  res.json({ deleted: req.params.id });
});

/** Mount the drafts router under the API prefix. */
export function mountRoutes(app: express.Application): void {
  app.use("/api", router);
}
