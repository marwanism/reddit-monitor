export interface DiscordMessage { id: string; content: string }

export interface DiscordClient {
  readConfigMessages(): Promise<DiscordMessage[]>;
  sendIngest(text: string): Promise<boolean>;
}

export async function retryDiscordRequest(
  request: () => Promise<{ ok: boolean; status: number; json?: () => Promise<any> }>,
): Promise<{ ok: boolean; status: number; json?: () => Promise<any> }> {
  let response = await request();
  for (let attempt = 0; attempt < 3 && (response.status === 429 || response.status >= 500); attempt++) {
    let delay = 250 * (attempt + 1);
    if (response.status === 429 && response.json) {
      const body = await response.json();
      delay = Math.ceil(Number(body.retry_after || 1) * 1000);
    }
    await new Promise((resolve) => setTimeout(resolve, delay));
    response = await request();
  }
  if (!response.ok) throw new Error(`Discord HTTP ${response.status}`);
  return response;
}
