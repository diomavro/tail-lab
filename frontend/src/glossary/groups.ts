import type { Concept, ConceptCategory } from '../content/concepts'

/* The Glossary's sections: the concepts grouped by category, in `order`
 * (docs/adr/0038: pure logic leaves the .tsx when its file moves). Lifted
 * from GlossaryView.tsx, with CATEGORY_ORDER and CONCEPT_LIST passed in
 * rather than read, so a planted list can test it. */

/** One section per category of `order` that has a concept, in that order;
 *  each section keeps `concepts`' order. An empty category gets no heading. */
export function groupByCategory(order: readonly ConceptCategory[], concepts: readonly Concept[]): [ConceptCategory, Concept[]][] {
  return order.map(
    (cat) => [cat, concepts.filter((c) => c.category === cat)] as [ConceptCategory, Concept[]],
  ).filter(([, list]) => list.length > 0)
}
