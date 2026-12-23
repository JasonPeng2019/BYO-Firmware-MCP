"""Runtime enforcement for the single-file Safety Layer v2 authority."""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import cast

from pyocd_debug_mcp.safety.linker import (
    BuildArtifactSelection,
    BuildEvidence,
    BuildRole,
    LinkerEvidenceError,
    extract_build_evidence,
)
from pyocd_debug_mcp.safety.map_build import (
    GenericSafetyMapDocument,
    MapGeometry,
    SafetyMapDocument,
    SafetyMapError,
    SafetyMapRepository,
    require_reconciled_authority,
)
from pyocd_debug_mcp.safety.regions import (
    ActionCategory,
    AddressRange,
    Allowed,
    Refusal,
    RegionKind,
    SafetyMap,
    calls_fitting,
)


class SafetyPolicyError(RuntimeError):
    """A Layer-2 request failed before any target mutation began."""

    def __init__(self, code: str, message: str, *, remedy: tuple[str, ...]) -> None:
        self.code = code
        self.remedy = remedy
        super().__init__(f"{message} Required remedy: {' then '.join(remedy)}.")


def refusal_error(result: Refusal, *, message: str | None = None) -> SafetyPolicyError:
    """Report one map refusal with the advice that belongs to it.

    The map was present and valid when it refused, so a safety refresh would
    replay the same reviewed sources and give the same answer. Refresh is named
    only by the errors raised when the map itself is missing, invalid or stale.
    This changes what a refusal says, never what is refused.
    """

    return SafetyPolicyError(
        result.code,
        message or result.reason,
        remedy=(result.remedy.rstrip("."),),
    )


@dataclass(frozen=True, slots=True)
class LoadedSafetyMap:
    document: SafetyMapDocument | GenericSafetyMapDocument
    safety_map: SafetyMap


class SafetyPolicy:
    def __init__(
        self,
        repository: SafetyMapRepository,
        *,
        authority_verifier: object | None = None,
    ) -> None:
        self.repository = repository
        self.authority_verifier = authority_verifier or require_reconciled_authority

    def load(self, board_id: str) -> LoadedSafetyMap:
        try:
            document = self.repository.load_current(board_id)
            self.authority_verifier(document)  # type: ignore[operator]
        except (SafetyMapError, ValueError) as exc:
            raise SafetyPolicyError(
                "safety/map-refresh-required",
                f"Board '{board_id}' has no complete current safety map: {exc}",
                remedy=("board_safety_refresh",),
            ) from exc
        return LoadedSafetyMap(document, document.safety_map)

    def current_aggregate(self, board_id: str) -> str:
        """Return the in-memory canonical map digest used by the run-scoped gate."""

        return self.load(board_id).document.canonical_digest

    def check_range(
        self,
        board_id: str,
        action: ActionCategory,
        requested: AddressRange,
    ) -> Allowed:
        result = self.load(board_id).safety_map.check(action, (requested,))
        if isinstance(result, Refusal):
            raise refusal_error(result)
        return result

    def check_memory_write(self, board_id: str, address: int, width_bits: int) -> Allowed:
        return self.check_range(
            board_id,
            ActionCategory.MEMORY_WRITE,
            AddressRange.from_start_size(address, width_bits // 8),
        )

    def check_memory_read(self, board_id: str, address: int, size_bytes: int) -> Allowed:
        requested = AddressRange.from_start_size(address, size_bytes)
        result = self.load(board_id).safety_map.check(ActionCategory.MEMORY_READ, (requested,))
        if isinstance(result, Refusal):
            raise refusal_error(
                result,
                message=f"Memory-read range {requested.to_document()} has region kind "
                f"'{result.classification.value}': {result.reason}",
            )
        return result

    def check_register_write(self, board_id: str, address: int) -> Allowed:
        return self.check_range(
            board_id,
            ActionCategory.REGISTER_WRITE,
            AddressRange.from_start_size(address, 4),
        )

    def check_breakpoint(
        self,
        board_id: str,
        address: int,
        elf_path: Path,
        *,
        document: SafetyMapDocument | GenericSafetyMapDocument | None = None,
    ) -> Allowed:
        """Require both stable partition authority and current-ELF executable evidence."""

        loaded = (
            LoadedSafetyMap(document, document.safety_map)
            if document is not None
            else self.load(board_id)
        )
        requested = AddressRange.from_start_size(address, 2)
        partition_result = loaded.safety_map.check(ActionCategory.FLASH_APPLICATION, (requested,))
        if isinstance(partition_result, Refusal):
            # A bootloader breakpoint is also valid when the reviewed map exposes
            # that partition. It is still checked against this call's ELF below.
            partition_result = loaded.safety_map.check(
                ActionCategory.FLASH_BOOTLOADER, (requested,)
            )
        if isinstance(partition_result, Refusal):
            document = loaded.document
            if (
                isinstance(document, GenericSafetyMapDocument)
                and document.deployment_policy["kind"] == "none"
                and document.partitions.bootloader is None
            ):
                # This replayable map has never had an artifact deployment
                # allocation, and a refresh only re-derives from the same
                # immutable sources, so it cannot create one. Point at the
                # existing guarded route that does establish it instead of
                # prescribing refresh that would repeat unchanged.
                raise SafetyPolicyError(
                    "safety/no-deployment-allocation",
                    f"Board '{board_id}' has no application deployment allocation yet, so no "
                    "address can be a breakpoint. Establish the allocation by deploying the "
                    "current build through the existing guarded route: accept a "
                    "flash_application-plan that binds the current ELF, then run "
                    "flash_application. Both steps need a live-validated board with the write "
                    "gate open (exact or processor-compatible identity), the current build "
                    "artifact, and a device support package that proves bounded sector "
                    "erase/program. A safety refresh cannot create this allocation.",
                    remedy=("flash_application-plan", "flash_application"),
                )
            # The map is current; what is wrong is the address. Say what it is
            # instead of prescribing a refresh that would repeat unchanged.
            kind = partition_result.classification
            where = (
                "not inside one mapped region"
                if kind is RegionKind.UNKNOWN
                else f"mapped as {kind.value}. {calls_fitting(kind)[:-1]}"
            )
            raise SafetyPolicyError(
                "safety/breakpoint-outside-partition",
                "The breakpoint is outside every reviewed executable deployment partition: "
                f"0x{address:08X} is {where}. A breakpoint needs a code address in the "
                "deployed application or bootloader flash.",
                remedy=(
                    "choose a function symbol or code address of the deployed build; a "
                    "safety refresh re-derives the same map unless its sources changed",
                ),
            )
        evidence = self._extract_runtime_evidence(BuildRole.APPLICATION, elf_path)
        executable = tuple(
            segment.runtime_range for segment in evidence.loadable_segments if segment.executable
        )
        if not any(region.contains(requested) for region in executable):
            raise SafetyPolicyError(
                "safety/not-executable",
                "The breakpoint is not inside a loadable executable section of the current ELF.",
                remedy=("select_current_elf",),
            )
        return Allowed(
            ActionCategory.BREAKPOINT,
            (requested,),
            partition_result.classifications,
        )

    def check_flash(
        self,
        board_id: str,
        role: BuildRole,
        artifact_path: Path,
        *,
        current_target: str,
        document: SafetyMapDocument | GenericSafetyMapDocument | None = None,
    ) -> BuildEvidence:
        loaded = (
            LoadedSafetyMap(document, document.safety_map)
            if document is not None
            else self.load(board_id)
        )
        expected_target = loaded.document.identity.pyocd_target
        if current_target != expected_target:
            raise SafetyPolicyError(
                "safety/target-mismatch",
                f"Live target '{current_target}' does not exactly match reviewed map target "
                f"'{expected_target}'.",
                remedy=("correct_board_assignment", "board_validate"),
            )
        partition = (
            loaded.document.partitions.application
            if role is BuildRole.APPLICATION
            else loaded.document.partitions.bootloader
        )
        if partition is None:
            raise SafetyPolicyError(
                "safety/partition-authority-unavailable",
                f"The reviewed map has no authoritative {role.value} partition.",
                remedy=("board_safety_refresh",),
            )

        artifact = artifact_path.expanduser().resolve()
        evidence = self._extract_runtime_evidence(role, artifact)
        action = (
            ActionCategory.FLASH_APPLICATION
            if role is BuildRole.APPLICATION
            else ActionCategory.FLASH_BOOTLOADER
        )
        if evidence.initial_stack_pointer is None or evidence.initial_stack_pointer < 4:
            raise SafetyPolicyError(
                "safety/vector-stack-invalid",
                "The ELF has no usable Cortex-M initial stack pointer.",
                remedy=("select_valid_build_artifact",),
            )
        stack_word = AddressRange.from_start_size(evidence.initial_stack_pointer - 4, 4)
        stack_result = loaded.safety_map.check(ActionCategory.MEMORY_WRITE, (stack_word,))
        if isinstance(stack_result, Refusal):
            raise SafetyPolicyError(
                "safety/vector-stack-outside-ram",
                "The vector-table initial stack pointer is outside reviewed writable RAM.",
                remedy=("select_correct_build",),
            )
        if evidence.reset_handler is None:
            raise SafetyPolicyError(
                "safety/vector-reset-invalid",
                "The ELF has no usable Cortex-M reset handler.",
                remedy=("select_valid_build_artifact",),
            )
        reset_range = AddressRange.from_start_size(evidence.reset_handler, 2)
        reset_result = loaded.safety_map.check(action, (reset_range,))
        if isinstance(reset_result, Refusal):
            raise SafetyPolicyError(
                "safety/vector-reset-outside-partition",
                "The vector-table reset handler is outside the reviewed deployment partition.",
                remedy=("select_correct_build",),
            )
        content_ranges = tuple(
            segment.load_range
            for segment in evidence.loadable_segments
            if segment.load_range is not None
        ) + tuple(evidence.hex_ranges)
        if not content_ranges:
            raise SafetyPolicyError(
                "safety/flash-content-missing",
                "The selected artifact contains no loadable flash content.",
                remedy=("select_valid_build_artifact",),
            )
        ranges: list[AddressRange] = list(content_ranges)
        if evidence.flash_partition is not None:
            ranges.append(evidence.flash_partition)
        if evidence.entry_point is not None:
            ranges.append(AddressRange.from_start_size(evidence.entry_point, 1))
        if evidence.vector_table is not None:
            ranges.append(AddressRange.from_start_size(evidence.vector_table, 8))
        for requested in ranges:
            result = loaded.safety_map.check(action, (requested,))
            if isinstance(result, Refusal):
                raise SafetyPolicyError(
                    "safety/flash-outside-partition",
                    f"Flash artifact range {requested.to_document()} is not fully inside the "
                    f"reviewed {role.value} partition: {result.reason}",
                    remedy=("select_correct_build",),
                )
        for sector in self._erase_sectors(loaded.document, content_ranges):
            result = loaded.safety_map.check(action, (sector,))
            if isinstance(result, Refusal):
                raise SafetyPolicyError(
                    "safety/erase-sector-outside-partition",
                    f"Required erase sector {sector.to_document()} exits the reviewed partition.",
                    remedy=("select_correct_build",),
                )
        return evidence

    def check_generic_application_candidate(
        self,
        board_id: str,
        artifact_path: Path,
        *,
        current_target: str,
        document: GenericSafetyMapDocument | None = None,
    ) -> tuple[BuildEvidence, tuple[AddressRange, ...]]:
        """Validate a generic application artifact against physical pack authority."""

        loaded = (
            LoadedSafetyMap(document, document.safety_map)
            if document is not None
            else self.load(board_id)
        )
        active_document = loaded.document
        if not isinstance(active_document, GenericSafetyMapDocument):
            raise SafetyPolicyError(
                "safety/partition-authority-unavailable",
                "Artifact-defined allocation is available only for a generic map.",
                remedy=("board_safety_refresh",),
            )
        if current_target.casefold() != active_document.identity.pyocd_target.casefold():
            raise SafetyPolicyError(
                "safety/target-mismatch",
                "The live target does not match the generic support record.",
                remedy=("correct_board_assignment", "board_validate"),
            )
        if (
            not active_document.geometry.erase_available
            or not active_document.geometry.erase_sectors
        ):
            raise SafetyPolicyError(
                "safety/geometry-incomplete",
                "The verified support package has no bounded sector erase/program proof.",
                remedy=("board_safety_refresh",),
            )
        evidence = self._extract_runtime_evidence(BuildRole.APPLICATION, artifact_path)
        if evidence.initial_stack_pointer is None or evidence.initial_stack_pointer < 4:
            raise SafetyPolicyError(
                "safety/vector-stack-invalid",
                "The ELF has no usable Cortex-M initial stack pointer.",
                remedy=("select_valid_build_artifact",),
            )
        stack_word = AddressRange.from_start_size(evidence.initial_stack_pointer - 4, 4)
        stack_result = loaded.safety_map.check(ActionCategory.MEMORY_WRITE, (stack_word,))
        if isinstance(stack_result, Refusal):
            raise SafetyPolicyError(
                "safety/vector-stack-outside-ram",
                "The vector-table initial stack pointer is outside verified writable RAM.",
                remedy=("select_correct_build",),
            )
        content_ranges = tuple(
            segment.load_range
            for segment in evidence.loadable_segments
            if segment.load_range is not None
        ) + tuple(evidence.hex_ranges)
        if not content_ranges:
            raise SafetyPolicyError(
                "safety/flash-content-missing",
                "The selected artifact contains no loadable flash content.",
                remedy=("select_valid_build_artifact",),
            )
        examined = list(content_ranges)
        if evidence.entry_point is not None:
            examined.append(AddressRange.from_start_size(evidence.entry_point, 1))
        if evidence.vector_table is not None:
            examined.append(AddressRange.from_start_size(evidence.vector_table, 8))
        if evidence.reset_handler is None:
            raise SafetyPolicyError(
                "safety/vector-reset-invalid",
                "The ELF has no usable Cortex-M reset handler.",
                remedy=("select_valid_build_artifact",),
            )
        examined.append(AddressRange.from_start_size(evidence.reset_handler, 2))
        if any(not active_document.geometry.contains_flash(item) for item in examined):
            raise SafetyPolicyError(
                "safety/flash-outside-physical-device",
                "The artifact is not wholly inside verified physical internal flash.",
                remedy=("select_correct_build",),
            )
        touched = self._erase_sectors(active_document, content_ranges)
        all_sectors = tuple(item.address_range for item in active_document.geometry.erase_sectors)
        first = min(all_sectors.index(item) for item in touched)
        last = max(all_sectors.index(item) for item in touched)
        allocation = all_sectors[first : last + 1]
        if any(left.end != right.start for left, right in zip(allocation, allocation[1:])):
            raise SafetyPolicyError(
                "safety/noncontiguous-application-allocation",
                "The artifact spans erase regions that cannot form one bounded application allocation.",
                remedy=("select_correct_build",),
            )
        if any(not _fully_covered(item, allocation) for item in examined):
            raise SafetyPolicyError(
                "safety/execution-outside-application-allocation",
                "Entry, vector, or reset execution evidence exits the content-derived allocation.",
                remedy=("select_correct_build",),
            )
        return evidence, allocation

    def _extract_runtime_evidence(self, role: BuildRole, artifact: Path) -> BuildEvidence:
        if artifact.suffix.casefold() in {".elf", ".axf"}:
            elf_path, hex_path = artifact, None
        elif artifact.suffix.casefold() == ".hex":
            companions = tuple(
                path
                for suffix in (".elf", ".axf")
                if (path := artifact.with_suffix(suffix)).is_file()
            )
            if len(companions) != 1:
                raise SafetyPolicyError(
                    "safety/hex-elf-companion-required",
                    "HEX flashing requires exactly one same-build, same-stem ELF or AXF companion.",
                    remedy=("collect_matching_elf_and_hex",),
                )
            elf_path, hex_path = companions[0], artifact
        else:
            raise SafetyPolicyError(
                "safety/flash-artifact-type",
                "Safety extraction requires an ELF, AXF, or HEX artifact.",
                remedy=("select_valid_build_artifact",),
            )
        try:
            return extract_build_evidence(
                BuildArtifactSelection(f"runtime_{role.value}", role, elf_path, None, hex_path)
            )
        except LinkerEvidenceError as exc:
            raise SafetyPolicyError(
                exc.code,
                str(exc),
                remedy=("select_valid_build_artifact",),
            ) from exc

    def _erase_sectors(
        self,
        document: SafetyMapDocument | GenericSafetyMapDocument,
        ranges: Sequence[AddressRange],
    ) -> tuple[AddressRange, ...]:
        geometry = document.geometry
        if not geometry.erase_available:
            raise SafetyPolicyError(
                "safety/geometry-incomplete",
                "The stable map has no verified erase-sector geometry.",
                remedy=("board_safety_refresh",),
            )
        if geometry.erase_sectors:
            explicit_sectors = tuple(item.address_range for item in geometry.erase_sectors)
            required = {
                sector
                for sector in explicit_sectors
                for requested in ranges
                if sector.overlaps(requested)
            }
            if any(not _fully_covered(requested, explicit_sectors) for requested in ranges):
                raise SafetyPolicyError(
                    "safety/geometry-incomplete",
                    "Reviewed erase geometry does not cover every flash range.",
                    remedy=("board_safety_refresh",),
                )
            return tuple(sorted(required))
        if isinstance(document, GenericSafetyMapDocument):
            raise SafetyPolicyError(
                "safety/geometry-incomplete",
                "The generic map has no explicit verified erase sectors.",
                remedy=("board_safety_refresh",),
            )
        geometry = cast(MapGeometry, geometry)
        assert geometry.erase_origin is not None and geometry.erase_size is not None
        sectors: set[AddressRange] = set()
        for requested in ranges:
            if requested.start < geometry.erase_origin:
                raise SafetyPolicyError(
                    "safety/geometry-incomplete",
                    "A flash range precedes the reviewed erase geometry origin.",
                    remedy=("board_safety_refresh",),
                )
            first = (
                geometry.erase_origin
                + ((requested.start - geometry.erase_origin) // geometry.erase_size)
                * geometry.erase_size
            )
            cursor = first
            while cursor < requested.end:
                sectors.add(AddressRange.from_start_size(cursor, geometry.erase_size))
                cursor += geometry.erase_size
        return tuple(sorted(sectors))


def _fully_covered(requested: AddressRange, sectors: Sequence[AddressRange]) -> bool:
    cursor = requested.start
    for sector in sorted(sectors):
        if sector.end <= cursor or sector.start >= requested.end:
            continue
        if sector.start > cursor:
            return False
        cursor = max(cursor, sector.end)
        if cursor >= requested.end:
            return True
    return False
