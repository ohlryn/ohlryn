import publishedSnapshot from '../../../../docs/examples/live-observation-v1.json'
import type { Snapshot } from '../types/observation'

export const exampleSnapshot = publishedSnapshot as unknown as Snapshot
