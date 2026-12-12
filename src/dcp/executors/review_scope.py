"""Extract the review scope without interpreting plans as evidence of changed files."""


def review_file_scope(packet):
    """Legacy packets without delivery evidence keep their original review contract.

    The live pipeline supplies verified files from the current candidate or the
    settled operation. Unknown coverage cannot downgrade a finding to a proposal.
    Neither opening hints nor a previous candidate can enlarge these lists.
    """
    result = {"owned_paths": list(packet.get("owned_paths") or ())}
    if "changed_files_verified" in packet:
        result["changed_files_verified"] = packet["changed_files_verified"] is True
        result["changed_files"] = list(packet.get("changed_files") or ())
    if "review_path_evidence" in packet:
        result["review_path_evidence"] = packet["review_path_evidence"]
    return result


def finding_scope(meta):
    if "changed_files_verified" not in meta:
        return meta.get("owned_paths") or ()
    if not meta["changed_files_verified"]:
        return ()
    return meta.get("changed_files") or ()
