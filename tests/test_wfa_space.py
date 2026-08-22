"""What a search may try, and in what order it tries it."""

from __future__ import annotations

import pytest

from ohlryn._validation import SpecValidationError
from ohlryn.wfa.space import ParameterCombination, ParameterSpaceSpec, expand


def _space(**overrides) -> ParameterSpaceSpec:
    fields = {"grid": {"fast": [5, 10], "slow": [20, 40, 60]}, "fixed": {"stake": 1_000.0}}
    fields.update(overrides)
    return ParameterSpaceSpec(**fields)


class TestExpansion:
    def test_every_combination_of_the_searched_values_is_offered(self) -> None:
        assert len(expand(_space())) == 6

    def test_held_values_ride_along_on_every_candidate(self) -> None:
        # The run needs all of them; only the search distinguishes the two kinds.
        for candidate in expand(_space()):
            assert candidate.values["stake"] == 1_000.0

    def test_the_order_is_fixed_by_the_declaration_not_by_the_mapping(self) -> None:
        """A search reruns the same candidates in the same order.

        Keys are visited sorted and each key's values in declared order, so two
        documents that differ only in key order name the same sequence.
        """

        one = expand(ParameterSpaceSpec(grid={"fast": [5, 10], "slow": [20, 40]}))
        other = expand(ParameterSpaceSpec(grid={"slow": [20, 40], "fast": [5, 10]}))

        assert [candidate.canonical for candidate in one] == [
            candidate.canonical for candidate in other
        ]
        assert one[0].canonical == (("fast", "int", 5), ("slow", "int", 20))
        assert one[1].canonical == (("fast", "int", 5), ("slow", "int", 40))

    def test_the_count_is_available_without_building_the_candidates(self) -> None:
        """The number that decides whether a search is worth starting.

        Expanding a space too large to run is the one thing a caller asking how
        large it is cannot afford to do first.
        """

        wide = ParameterSpaceSpec(grid={f"p{index}": [1, 2, 3, 4] for index in range(12)})

        assert wide.combination_count == 4**12
        assert _space().combination_count == len(expand(_space()))

    def test_a_candidate_orders_its_own_values(self) -> None:
        # The canonical form settles ties, so it cannot depend on how the
        # mapping that built it happened to be ordered.
        assert ParameterCombination(values={"b": 2, "a": 1}).canonical == (
            ("a", "int", 1),
            ("b", "int", 2),
        )

    def test_two_candidates_from_one_space_are_always_comparable(self) -> None:
        # This is what makes a tie-break total rather than best-effort.
        candidates = expand(_space())
        forms = sorted(candidate.canonical for candidate in candidates)

        assert len(set(forms)) == len(candidates)


class TestDeclaration:
    def test_booleans_need_no_special_kind(self) -> None:
        # A boolean parameter is a grid whose values are the two booleans.
        candidates = expand(ParameterSpaceSpec(grid={"use_stop": [True, False]}))

        assert [candidate.values["use_stop"] for candidate in candidates] == [True, False]

    def test_a_name_cannot_be_both_searched_and_held(self) -> None:
        # Both answer the same question, and a name that is both leaves which
        # answer wins to the merge order.
        with pytest.raises(SpecValidationError, match="both searched and fixed"):
            _space(grid={"fast": [5, 10]}, fixed={"fast": 7})

    def test_an_empty_grid_is_refused(self) -> None:
        with pytest.raises(SpecValidationError, match="at least one parameter"):
            _space(grid={})

    def test_a_parameter_offering_no_values_is_refused(self) -> None:
        with pytest.raises(SpecValidationError, match="at least one value"):
            _space(grid={"fast": []})

    def test_a_repeated_value_is_refused(self) -> None:
        # It would run the same candidate twice and let it win a tie with itself.
        with pytest.raises(SpecValidationError, match="repeats a value"):
            _space(grid={"fast": [5, 10, 5]})

    def test_a_candidate_is_told_apart_from_one_that_only_looks_equal(self) -> None:
        """`1`, `True` and `1.0` are one value to Python and three to a space.

        Selection breaks ties on the canonical form, so a form that compared on
        the value alone would call three candidates one and the order would stop
        being total exactly where it is needed.
        """

        one, yes, whole = (
            ParameterCombination(values={"n": 1}),
            ParameterCombination(values={"n": True}),
            ParameterCombination(values={"n": 1.0}),
        )

        assert len({one, yes, whole}) == 3
        assert one != yes and one != whole
        assert len({candidate.canonical for candidate in (one, yes, whole)}) == 3

    def test_values_equal_across_types_are_still_two_values(self) -> None:
        """`1` and `True` are equal in Python, and `1` and `1.0` are too.

        Calling them one value would silently drop a candidate the document
        asked for.
        """

        assert len(expand(ParameterSpaceSpec(grid={"n": [1, True]}))) == 2
        assert len(expand(ParameterSpaceSpec(grid={"n": [1, 1.0]}))) == 2

    @pytest.mark.parametrize("value", ["10", None, [1], {"a": 1}])
    def test_a_value_a_schedule_could_not_carry_is_refused(self, value: object) -> None:
        # A schedule states numbers and booleans, so searching for anything
        # else would search for values no schedule could record.
        with pytest.raises(SpecValidationError, match="number or a boolean"):
            _space(grid={"fast": [value]})

    def test_a_non_finite_value_is_refused(self) -> None:
        with pytest.raises(SpecValidationError, match="finite"):
            _space(grid={"fast": [float("inf")]})

    @pytest.mark.parametrize("name", ["", "   "])
    def test_a_blank_parameter_name_is_refused(self, name: str) -> None:
        with pytest.raises(SpecValidationError, match="non-blank"):
            _space(grid={name: [1]})

    def test_a_space_with_no_held_values_is_ordinary(self) -> None:
        assert expand(ParameterSpaceSpec(grid={"fast": [5]}))[0].values == {"fast": 5}
