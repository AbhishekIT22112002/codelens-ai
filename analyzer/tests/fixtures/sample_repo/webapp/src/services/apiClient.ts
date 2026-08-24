/** Minimal HTTP client shared by every front-end service. */

export interface RequestOptions {
  method: string;
  body?: unknown;
}

/** Common URL handling for concrete clients. */
export abstract class BaseClient {
  protected readonly baseUrl: string;

  constructor(baseUrl: string) {
    this.baseUrl = baseUrl;
  }

  /** Perform a request and decode its JSON body. */
  abstract request<T>(path: string, options: RequestOptions): Promise<T>;

  /** Join the configured base URL with a relative path. */
  buildUrl(path: string): string {
    return `${this.baseUrl}${path}`;
  }
}

/** A `fetch`-backed client. */
export class ApiClient extends BaseClient {
  async request<T>(path: string, options: RequestOptions): Promise<T> {
    const url = this.buildUrl(path);
    const response = await fetch(url, {
      method: options.method,
      body: options.body === undefined ? undefined : JSON.stringify(options.body),
    });
    if (!response.ok) {
      throw new Error(`request failed: ${response.status}`);
    }
    return (await response.json()) as T;
  }
}

/** Build the default client for a given base URL. */
export function createClient(baseUrl: string): ApiClient {
  return new ApiClient(baseUrl);
}
