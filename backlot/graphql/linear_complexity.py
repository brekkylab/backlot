"""What Linear charges a document, the `x-complexity` of its answer.

Linear's rate-limiting page gives 0.1 a property, 1 an object and a connection's children times its
page size, 50 by default. api.linear.app follows it in part, on 2026-10-26, 2026-10-31 and
2026-12-30 (UTC), as documents in `tests/test_linear.py` record:

- An object costs 1, 0.1 for each scalar selected under it, `__typename` among them, and what the
  objects under it cost. One whose selection is a single `id` field, aliased or not, costs 0.1 for
  itself; `id` in a fragment, or beside a field a directive leaves out, does not make it one.
- A paginated field costs its `first`, or its `last` without one, or 50 without either, times what
  is selected under it, its `nodes` and its `pageInfo` an object each. The fields of
  :data:`_ONE_ITEM` cost 1 and what is selected under them instead, whatever the page size is.
- A fragment costs what it selects at each spread, and what `@skip` or `@include` leaves out
  nothing.
- The sum over the document is rounded up once. It is a double, so 50 times 1.1 is charged 56.
- A document that costs 0, every field of it left out, was answered with no complexity header, and
  so was one whose variable gives null to a non-null argument of a field or directive it runs.
  One that costs more than 10,000 before rounding was refused with a 400 `Query too complex`.
"""

from __future__ import annotations

from graphql import (
    FieldNode,
    FragmentDefinitionNode,
    FragmentSpreadNode,
    GraphQLError,
    GraphQLSchema,
    SelectionSetNode,
    get_named_type,
)
from graphql.execution.collect_fields import should_include_node
from graphql.execution.values import get_argument_values, get_variable_values
from graphql.type.introspection import SchemaMetaFieldDef, TypeMetaFieldDef

from backlot.graphql.engine import Operation

#: The most a document Linear runs costs, before rounding.
MOST_A_DOCUMENT_COSTS = 10_000
_DEFAULT_PAGE_SIZE = 50
_META_FIELDS = {"__schema": SchemaMetaFieldDef, "__type": TypeMetaFieldDef}
_ON_AN_ISSUE = ("labels", "comments", "children", "attachments")

#: The paginated fields api.linear.app charged 1 and one item for, whatever `first` was, on
#: 2026-10-31 (UTC), as `Query.issues` was for `last` on 2026-12-30 (UTC).
_ONE_ITEM = frozenset(
    {
        ("Query", "issues"),
        ("Query", "searchIssues"),
        ("Document", "subscribers"),
        *(("Issue", name) for name in _ON_AN_ISSUE),
        *(("IssueSearchResult", name) for name in _ON_AN_ISSUE),
    }
)


def complexity(schema: GraphQLSchema, operation: Operation) -> float | None:
    """What ``operation``, a valid one, costs before it is rounded up to its `x-complexity`, or None
    where it costs 0, or its variables or an argument it gives null to are refused instead."""
    definition = operation.operation
    variables = get_variable_values(
        schema, list(definition.variable_definitions), operation.variables or {}
    )
    if isinstance(variables, list):  # The refusals of the variables.
        return None
    document = _Document(schema, operation, variables)
    root = schema.get_root_type(definition.operation)
    try:
        return document.selected(root, definition.selection_set) or None
    except GraphQLError:  # A null for a non-null argument.
        return None


class _Document:
    """The cost of the selections of one document."""

    def __init__(self, schema: GraphQLSchema, operation: Operation, variables: dict):
        self.schema = schema
        self.variables = variables
        self.fragments = {
            definition.name.value: definition
            for definition in operation.document.definitions
            if isinstance(definition, FragmentDefinitionNode)
        }
        # Each fragment is read once, so fragments that spread one another twice each cost no more
        # to read than their text.
        self.read: dict[str, float] = {}

    def selected(self, parent, selections: SelectionSetNode) -> float:
        """What ``selections`` cost on the type ``parent``."""
        cost = 0.0
        for node in selections.selections:
            if not should_include_node(self.variables, node):
                continue
            if isinstance(node, FieldNode):
                cost += self.field(parent, node)
            elif isinstance(node, FragmentSpreadNode):
                cost += self.fragment(node.name.value)
            else:
                on = node.type_condition
                # A root type added by `_with_roots` is absent from `schema.type_map` and can
                # select only `__typename`, just as `root` above is `None` for it.
                type_ = self.schema.type_map.get(on.name.value) if on else parent
                cost += self.selected(type_, node.selection_set)
        return cost

    def fragment(self, name: str) -> float:
        if name not in self.read:
            definition = self.fragments[name]
            type_ = self.schema.type_map.get(definition.type_condition.name.value)
            self.read[name] = self.selected(type_, definition.selection_set)
        return self.read[name]

    def field(self, parent, node: FieldNode) -> float:
        name = node.name.value
        if node.selection_set is None:
            return 0.1
        field = _META_FIELDS.get(name) or parent.fields[name]
        arguments = get_argument_values(field, node, self.variables)
        cost = self.selected(get_named_type(field.type), node.selection_set)
        if "first" in field.args and (parent.name, name) not in _ONE_ITEM:
            sizes = (arguments.get("first"), arguments.get("last"), _DEFAULT_PAGE_SIZE)
            return next(size for size in sizes if size and size > 0) * cost
        only, *others = node.selection_set.selections
        id_alone = not others and isinstance(only, FieldNode) and only.name.value == "id"
        return cost + (0.1 if id_alone else 1)
