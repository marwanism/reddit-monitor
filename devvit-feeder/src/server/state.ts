export interface StateStore {
  get(key: string): Promise<string | null>;
  set(key: string, value: string): Promise<void>;
  delete(keys: string[]): Promise<void>;
  keys(pattern: string): Promise<string[]>;
  acquire(key: string, expirySeconds: number): Promise<boolean>;
  release(key: string): Promise<void>;
  zAdd(key: string, id: string, score: number): Promise<void>;
  zRange(key: string): Promise<Array<{ id: string; score: number }>>;
  zRemRangeByScore(key: string, maxScore: number): Promise<void>;
  increment(key: string, field: string, amount: number): Promise<void>;
  getCounter(key: string, field: string): Promise<number>;
  resetCounter(key: string): Promise<void>;
}
