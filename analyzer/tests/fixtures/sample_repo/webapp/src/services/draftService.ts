/** Front-end service that talks to the drafts API. */

import { ApiClient, createClient } from "./apiClient";

export interface Draft {
  id: string;
  weightKg: number;
  distanceKm: number;
}

/** Reads and prices drafts through the HTTP API. */
export class DraftService {
  private readonly client: ApiClient;

  constructor(baseUrl: string = "/api") {
    this.client = createClient(baseUrl);
  }

  /** Return every draft visible to the current user. */
  async listDrafts(): Promise<Draft[]> {
    return this.client.request<Draft[]>("/drafts", { method: "GET" });
  }

  /** Ask the backend to price a single draft. */
  async quote(draft: Draft): Promise<number> {
    const result = await this.client.request<{ price: number }>("/drafts/quote", {
      method: "POST",
      body: draft,
    });
    return result.price;
  }
}

export const draftService = new DraftService();
