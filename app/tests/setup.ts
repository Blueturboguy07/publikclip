import * as fc from 'fast-check'

// Fixed seed: a failure reproduces on every machine.
fc.configureGlobal({ seed: 20261224, numRuns: 300 })
