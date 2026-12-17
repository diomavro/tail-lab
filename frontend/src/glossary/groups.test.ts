import { describe, expect, test } from 'vitest'
import { CATEGORY_ORDER, CONCEPT_LIST, type Concept, type ConceptCategory } from '../content/concepts'
import { groupByCategory } from './groups'

/* The Glossary renders one section per category. It must hold every concept
 * exactly once (a concept missing here is a figure the site prints with no
 * definition to look up), in the categories' stated order, and never print a
 * heading over nothing. */

const concept = (id: string, category: ConceptCategory): Concept => ({
  id,
  term: id,
  category,
  short: '',
  intuition: '',
  howToRead: '',
})

describe('groupByCategory', () => {
  test('sections follow the stated order, not the order concepts are listed in', () => {
    const list = [concept('r', 'regime'), concept('t', 'thesis'), concept('m', 'metric')]
    expect(groupByCategory(['thesis', 'metric', 'regime'], list).map(([cat]) => cat)).toEqual(['thesis', 'metric', 'regime'])
  })
  test('within a section, concepts keep their listed order', () => {
    const list = [concept('b', 'metric'), concept('a', 'metric'), concept('c', 'metric')]
    expect(groupByCategory(['metric'], list)[0]![1].map((c) => c.id)).toEqual(['b', 'a', 'c'])
  })
  test('a category with no concept gets no section, so no heading over nothing', () => {
    const list = [concept('t', 'thesis'), concept('r', 'regime')]
    expect(groupByCategory(['thesis', 'metric', 'regime'], list)).toEqual([
      ['thesis', [list[0]]],
      ['regime', [list[1]]],
    ])
  })
  test('the real glossary holds every concept exactly once, under its own category', () => {
    const groups = groupByCategory(CATEGORY_ORDER, CONCEPT_LIST)
    const shown = groups.flatMap(([cat, cs]) => cs.map((c) => [c.id, cat, c.category]))
    expect(shown.map(([id]) => id).sort()).toEqual(CONCEPT_LIST.map((c) => c.id).sort())
    for (const [, cat, own] of shown) expect(cat).toBe(own)
  })
})
