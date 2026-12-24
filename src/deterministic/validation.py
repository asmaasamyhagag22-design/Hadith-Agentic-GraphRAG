"""Check the composition boundary before projecting or rendering any records."""

from src.sanad_context import (
    INVALID_LOCAL_HADITH_ID, LINKED_BUT_NO_RECORDED_ISNAD,
    LINKED_WITH_RECORDED_ISNAD, NO_ACCEPTED_MIS_LINK,
)


def consistent(ctx: dict, hadith_id: int) -> bool:
    if ctx["requested_local_id"] != hadith_id:
        return False
    local, link, mis = ctx["local_hadith"], ctx["linkage"], ctx["mis_hadith"]
    chains = ctx["isnads"]
    status = ctx["status"]
    if len(chains) != ctx["isnad_count"]:
        return False
    if status == INVALID_LOCAL_HADITH_ID:
        return not (local or link or mis or chains)
    if not local or local["local_id"] != hadith_id:
        return False
    if status == NO_ACCEPTED_MIS_LINK:
        return not (link or mis or chains)
    if not link or not mis or not ctx["basis"]:
        return False
    if (link["mis_book_no"], link["mis_hadith_no"]) != (mis["book_no"], mis["hadith_no"]):
        return False
    if (link["link_status"] != "ACCEPTED_LINK_V1" or mis["recorded_in"] != "MIS"
            or not link["linkage_version"] or not link["linkage_artifact_sha256"]):
        return False
    if not chains:
        return status == LINKED_BUT_NO_RECORDED_ISNAD
    if (status != LINKED_WITH_RECORDED_ISNAD or
            len(chains) != ctx["declared_sanad_count"] or
            len(chains) != mis["declared_sanad_count"]):
        return False

    seen = set()
    for chain in chains:
        number = chain["sanad_no"]
        if not number.isdecimal() or int(number) <= 0 or number in seen:
            return False
        seen.add(number)
        rows = chain["narrators"]
        if (len(rows) < 2 or len(rows) != chain["narrator_count"]
                or len(rows) != chain["step_count"] + 1):
            return False
        for pos, row in enumerate(rows, 1):
            if (row["chain_position"] != pos or not row["narrator_id"]
                    or not (row["name_ar_mapped"] or row["name_ar"])):
                return False
    return True
