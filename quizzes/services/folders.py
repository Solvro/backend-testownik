from rest_framework import serializers

from quizzes.models import Folder


def folder_with_ancestors(folder):
    """The folder followed by its ancestors, up to the owner's root folder.

    Folders saved before moves were fully validated can form a cycle or put the root folder
    inside another one, so the walk also ends at the root folder and at a folder seen before.
    """
    chain = []
    seen = set()
    root_id = folder.owner.root_folder_id
    while folder and folder.id not in seen:
        chain.append(folder)
        if folder.id == root_id:
            break
        seen.add(folder.id)
        folder = folder.parent
    return chain


def validate_folder_move(folder, parent, *, name=None):
    """Check that ``folder``, renamed to ``name`` if given, can be moved into ``parent``."""
    name = name or folder.name

    if folder.is_root:
        raise serializers.ValidationError("The root folder cannot be moved.")

    if folder == parent:
        raise serializers.ValidationError("You cannot move a folder into itself.")

    if parent.folder_type in Folder.PROTECTED_FOLDER_TYPES:
        raise serializers.ValidationError(
            f"Cannot move folders into {parent.get_folder_type_display().lower()} folder."
        )

    if folder in folder_with_ancestors(parent):
        raise serializers.ValidationError("You cannot move a folder into its own subfolder.")

    if Folder.objects.filter(owner=folder.owner, parent=parent, name=name).exclude(id=folder.id).exists():
        raise serializers.ValidationError(f"A folder with the name '{name}' already exists in this destination.")
