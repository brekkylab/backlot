"""What Linear charges a document, the `x-complexity` of its answer.

Linear's rate-limiting page gives 0.1 a property, 1 an object and a connection's children times its
page size, 50 by default. api.linear.app follows it in part: the rule here gives the `x-complexity`
of each of the 129 documents it answered on 2026-10-26, 2026-10-31 and 2026-12-30 (UTC), a sample of
which `tests/test_linear.py` holds.

- An object costs 1, 0.1 for each scalar selected under it, and what the objects under it cost.
  One whose selection is `id` alone costs 0.2, and `__typename` costs nothing, but beside the `id`
  it makes the object cost 1.1.
- A paginated field costs its `first`, or 50 where that is absent or 0, times what is selected under
  it, its `nodes` and its `pageInfo` an object each. The fields of :data:`_ONE_ITEM` cost 1 and what
  is selected under them instead, whatever `first` is.
- The sum over the document is rounded up once, and is 1 at the least.

No document of that sample holds a fragment, a variable, a directive or `last`, so these are
Backlot's own reading of the rule: it charges a fragment what it selects at each spread, reads
`first` from its variable, charges a field whatever its `@skip` or `@include` says, and does not
read `last`.
"""

from __future__ import annotations

from graphql import (
    FieldNode,
    FragmentDefinitionNode,
    FragmentSpreadNode,
    GraphQLInt,
    GraphQLSchema,
    SelectionSetNode,
    get_named_type,
    value_from_ast,
)
from graphql.execution.values import get_variable_values
from graphql.type.introspection import SchemaMetaFieldDef, TypeMetaFieldDef

from backlot.graphql.engine import Operation

_DEFAULT_FIRST = 50
_META_FIELDS = {"__schema": SchemaMetaFieldDef, "__type": TypeMetaFieldDef}
_ON_AN_ISSUE = ("labels", "comments", "children", "attachments")

#: The paginated fields api.linear.app charged 1 and one item for, whatever `first` was, on
#: 2026-10-31 (UTC).
_ONE_ITEM = frozenset(
    {
        ("Query", "issues"),
        ("Query", "searchIssues"),
        ("Document", "subscribers"),
        *(("Issue", name) for name in _ON_AN_ISSUE),
        *(("IssueSearchResult", name) for name in _ON_AN_ISSUE),
    }
)


def complexity(schema: GraphQLSchema, operation: Operation) -> int:
    """The `x-complexity` of ``operation``, a valid one whose variables ``schema`` accepts."""
    definition = operation.operation
    variables = get_variable_values(
        schema, list(definition.variable_definitions), operation.variables or {}
    )
    document = _Document(schema, operation, variables if isinstance(variables, dict) else {})
    tenths, _ = document.selected(
        schema.get_root_type(definition.operation), definition.selection_set
    )
    return max(-(-tenths // 10), 1)


class _Document:
    """The cost of the selections of one document, in tenths of a point."""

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
        self.read: dict[str, tuple[int, bool]] = {}

    def selected(self, parent, selections: SelectionSetNode) -> tuple[int, bool]:
        """What ``selections`` cost on the type ``parent``, and whether they are `id` alone."""
        tenths, id_alone = 0, True
        for node in selections.selections:
            if isinstance(node, FieldNode):
                cost, is_id = self.field(parent, node), node.name.value == "id"
            elif isinstance(node, FragmentSpreadNode):
                cost, is_id = self.fragment(node.name.value)
            else:
                on = node.type_condition
                type_ = self.schema.type_map[on.name.value] if on else parent
                cost, is_id = self.selected(type_, node.selection_set)
            tenths += cost
            id_alone = id_alone and is_id
        return tenths, id_alone

    def fragment(self, name: str) -> tuple[int, bool]:
        if name not in self.read:
            definition = self.fragments[name]
            type_ = self.schema.type_map[definition.type_condition.name.value]
            self.read[name] = self.selected(type_, definition.selection_set)
        return self.read[name]

    def field(self, parent, node: FieldNode) -> int:
        name = node.name.value
        if name == "__typename":
            return 0
        if node.selection_set is None:
            return 1
        field = _META_FIELDS.get(name) or parent.fields[name]
        tenths, id_alone = self.selected(get_named_type(field.type), node.selection_set)
        if "first" not in field.args:
            return 2 if id_alone else 10 + tenths
        if (parent.name, name) in _ONE_ITEM:
            return 10 + tenths
        return self.first(node) * tenths

    def first(self, node: FieldNode) -> int:
        for argument in node.arguments:
            if argument.name.value == "first":
                value = value_from_ast(argument.value, GraphQLInt, self.variables)
                if isinstance(value, int) and value > 0:
                    return value
        return _DEFAULT_FIRST
