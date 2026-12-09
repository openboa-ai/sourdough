declare module "node:child_process" {
  export interface SpawnSyncOptionsWithStringEncoding {
    cwd?: string;
    encoding: "utf8";
    env?: Record<string, string | undefined>;
    maxBuffer?: number;
    timeout?: number;
  }

  export interface SpawnSyncReturns<T> {
    status: number | null;
    stdout: T;
    stderr: T;
    error?: Error;
  }

  export function spawnSync(
    command: string,
    args: readonly string[],
    options: SpawnSyncOptionsWithStringEncoding,
  ): SpawnSyncReturns<string>;
}

declare module "node:fs" {
  export interface Dirent {
    readonly name: string;
    isDirectory(): boolean;
    isFile(): boolean;
  }

  export function existsSync(filePath: string): boolean;
  export function mkdirSync(dirPath: string, options?: { recursive?: boolean }): string | undefined;
  export function mkdtempSync(prefix: string): string;
  export function readFileSync(filePath: string, encoding: "utf8"): string;
  export function readdirSync(dirPath: string, options: { withFileTypes: true }): Dirent[];
  export function rmSync(
    targetPath: string,
    options?: { recursive?: boolean; force?: boolean },
  ): void;
  export function writeFileSync(filePath: string, data: string, encoding?: "utf8"): void;
}

declare module "node:os" {
  export function tmpdir(): string;
}

declare module "node:path" {
  export function dirname(filePath: string): string;
  export function isAbsolute(filePath: string): boolean;
  export function join(...paths: string[]): string;
  export function relative(from: string, to: string): string;
  export function resolve(...paths: string[]): string;
}

declare module "node:process" {
  export const env: Record<string, string | undefined>;
  export const platform: string;
}

declare module "node:url" {
  export function fileURLToPath(url: string | URL): string;
}
