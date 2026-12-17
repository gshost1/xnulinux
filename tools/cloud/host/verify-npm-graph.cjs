// SPDX-License-Identifier: GPL-2.0-only
// Offline npm lock graph verification with npm's bundled Arborist. Never installs, fetches, runs npm or executes
// package scripts.
'use strict'

const fs = require('node:fs')
const path = require('node:path')
const assert = require('node:assert/strict')
const { createRequire } = require('node:module')

const ROOT_UNSUPPORTED_FIELDS = [
  'devDependencies',
  'optionalDependencies',
  'peerDependencies',
  'workspaces',
  'overrides',
]

class InputError extends Error {}
class VerificationError extends Error {}

function isObject (value) {
  return value !== null && typeof value === 'object' && !Array.isArray(value)
}

function errorLine (error) {
  if (!error || !error.message) {
    return 'unknown error'
  }
  return error.message.split('\n')[0]
}

function readJson (file, label) {
  let text
  try {
    text = fs.readFileSync(file, 'utf8')
  } catch (error) {
    throw new InputError(`${label} ${file}: ${errorLine(error)}`)
  }
  try {
    const result = JSON.parse(text)
    if (!isObject(result)) {
      throw new InputError(`${label} ${file}: top-level JSON value is not an object`)
    }
    return result
  } catch (error) {
    if (error instanceof InputError) {
      throw error
    }
    throw new InputError(`${label} ${file}: invalid JSON: ${errorLine(error)}`)
  }
}

function requireNpmModule (npmPath, name) {
  let requireNpm
  try {
    requireNpm = createRequire(fs.realpathSync(npmPath))
  } catch (error) {
    throw new InputError(`npm module resolution anchor ${npmPath}: ${errorLine(error)}`)
  }
  try {
    return requireNpm(name)
  } catch (error) {
    throw new InputError(`npm bundled module ${name}: unavailable: ${errorLine(error)}`)
  }
}

function rejectUnsupportedRootFields (object, label) {
  const present = ROOT_UNSUPPORTED_FIELDS.filter(field => Object.prototype.hasOwnProperty.call(object, field))
  if (present.length) {
    throw new InputError(`${label}: unsupported root dependency group or field: ${present.join(', ')}`)
  }
}

function dependencyObject (value, label) {
  if (!isObject(value)) {
    throw new VerificationError(`${label}: dependencies is not a dependency map`)
  }
  for (const [name, spec] of Object.entries(value)) {
    if (typeof spec !== 'string') {
      throw new VerificationError(`${label}: dependency ${name} does not have a string requirement`)
    }
  }
  return value
}

function exactVersion (spec, semver, label) {
  let valid = null
  try {
    valid = typeof spec === 'string' ? semver.valid(spec) : null
  } catch (error) {
    throw new VerificationError(`${label}: version ${JSON.stringify(spec)} is invalid: ${errorLine(error)}`)
  }
  if (valid !== spec) {
    throw new VerificationError(`${label}: version ${JSON.stringify(spec)} is not an exact valid semver version`)
  }
}

function validateLockShape (lock, manifest, semver) {
  if (lock.lockfileVersion !== 3) {
    throw new InputError('package-lock.json: lockfileVersion is not 3')
  }
  if (!isObject(lock.packages)) {
    throw new InputError('package-lock.json: packages is not an object')
  }
  const root = lock.packages['']
  if (!isObject(root)) {
    throw new InputError('package-lock.json: packages has no object root location')
  }
  rejectUnsupportedRootFields(root, 'package-lock.json root')
  rejectUnsupportedRootFields(manifest, 'package.json root')

  const lockDependencies = dependencyObject(root.dependencies, 'package-lock.json root')
  const manifestDependencies = dependencyObject(manifest.dependencies, 'package.json root')
  if (!Object.keys(lockDependencies).length) {
    throw new VerificationError('package-lock.json root: no direct dependencies')
  }
  try {
    assert.deepStrictEqual(manifestDependencies, lockDependencies)
  } catch (error) {
    throw new VerificationError('package.json and package-lock.json root dependencies differ')
  }
  for (const [name, spec] of Object.entries(lockDependencies)) {
    exactVersion(spec, semver, `package-lock.json root dependency ${name}`)
  }

  const entries = Object.entries(lock.packages)
  for (const [location, entry] of entries) {
    if (!isObject(entry)) {
      throw new InputError(`package-lock.json: ${location || '<root>'} lock entry is not an object`)
    }
    if (entry.link) {
      throw new InputError(`package-lock.json: ${location || '<root>'} is a link entry`)
    }
    if (location) {
      exactVersion(entry.version, semver, `package-lock.json entry ${location}`)
    }
  }
  return entries
}

function shadowLockExists (dir) {
  const shadow = path.join(dir, 'npm-shrinkwrap.json')
  try {
    fs.lstatSync(shadow)
    return true
  } catch (error) {
    if (error && error.code === 'ENOENT') {
      return false
    }
    throw new InputError(`npm-shrinkwrap.json ${shadow}: ${errorLine(error)}`)
  }
}

function validateTree (tree, entries) {
  if (!tree || !tree.inventory || typeof tree.inventory.get !== 'function') {
    throw new VerificationError('Arborist did not return a lock inventory')
  }
  if (tree.inventory.size !== entries.length) {
    throw new VerificationError(
      `Arborist inventory size mismatch: lock entries ${entries.length}, inventory ${tree.inventory.size}`)
  }

  const reachable = new Set([tree])
  for (const parent of reachable) {
    for (const edge of parent.edgesOut.values()) {
      if (edge.to) {
        reachable.add(edge.to)
      }
    }
  }

  for (const [location] of entries) {
    const node = tree.inventory.get(location)
    const display = location || '<root>'
    if (!node) {
      throw new VerificationError(`Arborist inventory missing lock location ${display}`)
    }
    if (node.location !== location) {
      throw new VerificationError(
        `Arborist inventory location mismatch for ${display}: node location ${node.location || '<root>'}`)
    }
    if (!reachable.has(node)) {
      throw new VerificationError(`unreachable package-lock entry ${display}`)
    }
    if (node.isLink) {
      throw new VerificationError(`linked package-lock entry ${display}`)
    }
    if (node.extraneous) {
      throw new VerificationError(`extraneous package-lock entry ${display}`)
    }
    for (const edge of node.edgesOut.values()) {
      let valid = false
      let edgeError = 'unknown edge error'
      try {
        valid = edge.valid
        edgeError = edge.error || 'unresolved'
      } catch (error) {
        throw new VerificationError(
          `invalid dependency ${display} -> ${edge.name}: edge evaluation failed: ${errorLine(error)}`)
      }
      if (!valid || (!edge.to && !edge.optional)) {
        throw new VerificationError(`invalid dependency ${display} -> ${edge.name}: ${edgeError}`)
      }
    }
  }
}

async function verify (dirArgument, npmPath) {
  let dir
  try {
    dir = fs.realpathSync(dirArgument)
    if (!fs.statSync(dir).isDirectory()) {
      throw new InputError(`DIRECTORY ${dirArgument}: not a directory`)
    }
  } catch (error) {
    if (error instanceof InputError) {
      throw error
    }
    throw new InputError(`DIRECTORY ${dirArgument}: ${errorLine(error)}`)
  }
  if (shadowLockExists(dir)) {
    throw new InputError(`npm-shrinkwrap.json ${path.join(dir, 'npm-shrinkwrap.json')}: shadow lock is unsupported`)
  }

  const Arborist = requireNpmModule(npmPath, '@npmcli/arborist')
  const semver = requireNpmModule(npmPath, 'semver')
  const lock = readJson(path.join(dir, 'package-lock.json'), 'package-lock.json')
  const manifest = readJson(path.join(dir, 'package.json'), 'package.json')
  const entries = validateLockShape(lock, manifest, semver)

  let tree
  try {
    tree = await new Arborist({ path: dir, offline: true, ignoreScripts: true }).loadVirtual()
  } catch (error) {
    throw new VerificationError(`Arborist loadVirtual failed: ${errorLine(error)}`)
  }
  validateTree(tree, entries)
}

async function main () {
  if (process.argv.length !== 4) {
    throw new InputError('usage: node verify-npm-graph.cjs DIRECTORY NPM_PATH')
  }
  await verify(process.argv[2], process.argv[3])
  process.stdout.write('verify-npm-graph: ok\n')
}

main().catch(error => {
  const status = error instanceof InputError ? 2 : 1
  const label = error instanceof Error ? error.message : String(error)
  console.error(`verify-npm-graph: ${label.split('\n')[0]}`)
  process.exitCode = status
})
