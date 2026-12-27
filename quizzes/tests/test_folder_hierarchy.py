from django.contrib.auth import get_user_model
from django.urls import reverse
from rest_framework import status
from rest_framework.test import APITestCase

from quizzes.models import Folder, FolderType, Quiz, SharedFolder

User = get_user_model()


class FolderHierarchyTestCase(APITestCase):
    def setUp(self):
        self.user = self.create_user("owner")
        self.root = self.user.root_folder
        self.parent = self.create_folder("Parent", self.root)
        self.child = self.create_folder("Child", self.parent)
        self.grandchild = self.create_folder("Grandchild", self.child)
        self.client.force_authenticate(user=self.user)

    @staticmethod
    def create_user(name):
        user = User.objects.create_user(email=f"{name}@example.com", password="password123")
        user.refresh_from_db()
        return user

    def create_folder(self, name, parent):
        return Folder.objects.create(name=name, owner=self.user, parent=parent)

    def patch_folder(self, folder, data):
        return self.client.patch(reverse("folder-detail", kwargs={"pk": folder.pk}), data, format="json")

    def assert_parent(self, folder, parent):
        folder.refresh_from_db()
        self.assertEqual(folder.parent_id, parent.pk if parent else None)


class FolderParentValidationTests(FolderHierarchyTestCase):
    """PATCH with `parent` and the move action apply the same rules."""

    def change_parent(self, method, folder, parent):
        parent_id = str(parent.pk) if parent else None
        if method == "patch":
            return self.patch_folder(folder, {"parent": parent_id})
        url = reverse("folder-move", kwargs={"pk": folder.pk})
        return self.client.post(url, {"parent_id": parent_id}, format="json")

    def assert_rejected(self, folder, parent, message):
        original_parent = folder.parent
        for method, attr in (("patch", "parent"), ("move", "parent_id")):
            with self.subTest(method=method):
                response = self.change_parent(method, folder, parent)
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
                error = response.data["errors"][0]
                self.assertEqual((error["attr"], error["detail"]), (attr, message))
                self.assert_parent(folder, original_parent)

    def test_folder_cannot_be_moved_into_itself(self):
        self.assert_rejected(self.parent, self.parent, "You cannot move a folder into itself.")

    def test_folder_cannot_be_moved_into_its_descendants(self):
        for descendant in (self.child, self.grandchild):
            with self.subTest(descendant=descendant.name):
                self.assert_rejected(self.parent, descendant, "You cannot move a folder into its own subfolder.")

    def test_root_folder_cannot_be_moved(self):
        self.assert_rejected(self.root, self.parent, "The root folder cannot be moved.")

    def test_duplicate_name_in_destination_is_rejected(self):
        self.create_folder("Child", self.root)
        self.assert_rejected(
            self.child, self.root, "A folder with the name 'Child' already exists in this destination."
        )

    def test_folder_can_be_moved(self):
        for method in ("patch", "move"):
            with self.subTest(method=method):
                Folder.objects.filter(pk=self.grandchild.pk).update(parent=self.child)
                response = self.change_parent(method, self.grandchild, self.parent)
                self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
                self.assert_parent(self.grandchild, self.parent)

    def test_empty_parent_means_the_root_folder(self):
        for method in ("patch", "move"):
            with self.subTest(method=method):
                Folder.objects.filter(pk=self.grandchild.pk).update(parent=self.child)
                response = self.change_parent(method, self.grandchild, None)
                self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
                self.assert_parent(self.grandchild, self.root)

    def test_empty_parent_without_a_root_folder_keeps_the_folder_at_the_top_level(self):
        User.objects.filter(pk=self.user.pk).update(root_folder=None)
        self.client.force_authenticate(user=User.objects.get(pk=self.user.pk))
        for method in ("patch", "move"):
            with self.subTest(method=method):
                Folder.objects.filter(pk=self.child.pk).update(parent=self.parent)
                self.child.refresh_from_db()
                response = self.change_parent(method, self.child, None)
                self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
                self.assert_parent(self.child, None)

    def test_rename_and_move_checks_the_new_name(self):
        self.create_folder("Taken", self.root)
        response = self.patch_folder(self.child, {"name": "Taken", "parent": str(self.root.pk)})
        self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST)
        self.assert_parent(self.child, self.parent)

        self.create_folder("Child", self.root)
        response = self.patch_folder(self.child, {"name": "Free", "parent": str(self.root.pk)})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assert_parent(self.child, self.root)

    def test_unchanged_parent_is_not_a_move(self):
        for folder, parent in ((self.root, None), (self.child, str(self.parent.pk))):
            with self.subTest(folder=folder.name):
                response = self.patch_folder(folder, {"name": "Renamed", "parent": parent})
                self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
                self.assertEqual((response.data["name"], str(response.data["parent"])), ("Renamed", str(parent)))


class FolderCycleTests(FolderHierarchyTestCase):
    """Folders saved with a cycle before it was rejected must stay readable and repairable."""

    def library(self, folder):
        return self.client.get(reverse("library-folder", kwargs={"folder_id": folder.pk}))

    def path(self, folder):
        response = self.library(folder)
        self.assertEqual(response.status_code, status.HTTP_200_OK)
        return [entry["name"] for entry in response.data["path"]]

    def test_library_opens_folders_in_a_cycle(self):
        Folder.objects.filter(pk=self.parent.pk).update(parent=self.grandchild)
        self.assertEqual(self.path(self.child), ["Grandchild", "Parent", "Child"])

    def test_library_path_starts_at_the_root_folder_when_it_has_a_parent(self):
        Folder.objects.filter(pk=self.root.pk).update(parent=self.child)
        self.assertEqual(self.path(self.root), [self.root.name])
        self.assertEqual(self.path(self.child), [self.root.name, "Parent", "Child"])

    def test_access_check_ends_for_folders_in_a_cycle(self):
        Folder.objects.filter(pk=self.parent.pk).update(parent=self.grandchild)
        other = self.create_user("other")
        self.client.force_authenticate(user=other)
        self.assertEqual(self.library(self.child).status_code, status.HTTP_403_FORBIDDEN)

        SharedFolder.objects.create(folder=self.parent, user=other)
        self.assertEqual(self.path(self.child), ["Parent", "Child"])

    def test_cycle_can_be_repaired_by_moving_a_folder_to_the_root(self):
        Folder.objects.filter(pk=self.parent.pk).update(parent=self.grandchild)
        response = self.patch_folder(self.parent, {"parent": str(self.root.pk)})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assertEqual(self.path(self.grandchild), [self.root.name, "Parent", "Child", "Grandchild"])

    def test_root_folder_can_only_be_taken_out_of_another_folder(self):
        for url, field in (
            (reverse("folder-detail", kwargs={"pk": self.root.pk}), "parent"),
            (reverse("folder-move", kwargs={"pk": self.root.pk}), "parent_id"),
        ):
            with self.subTest(field=field):
                Folder.objects.filter(pk=self.root.pk).update(parent=self.child)
                self.client.force_authenticate(user=User.objects.get(pk=self.user.pk))
                request = self.client.patch if field == "parent" else self.client.post

                response = request(url, {field: str(self.parent.pk)}, format="json")
                self.assertEqual(response.status_code, status.HTTP_400_BAD_REQUEST, response.data)
                self.assert_parent(self.root, self.child)

                response = request(url, {field: None}, format="json")
                self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
                self.assert_parent(self.root, None)

        response = self.client.delete(reverse("folder-detail", kwargs={"pk": self.parent.pk}))
        self.assertEqual(response.status_code, status.HTTP_204_NO_CONTENT)
        self.assertTrue(Folder.objects.filter(pk=self.root.pk).exists())

    def test_folder_can_be_moved_into_a_cycle_it_is_not_part_of(self):
        Folder.objects.filter(pk=self.parent.pk).update(parent=self.grandchild)
        outside = self.create_folder("Outside", self.root)
        response = self.patch_folder(outside, {"parent": str(self.child.pk)})
        self.assertEqual(response.status_code, status.HTTP_200_OK, response.data)
        self.assert_parent(outside, self.child)


class FolderDeleteTests(FolderHierarchyTestCase):
    def delete(self, folder):
        return self.client.delete(reverse("folder-detail", kwargs={"pk": folder.pk}))

    def assert_conflict(self, response, code):
        self.assertEqual(response.status_code, status.HTTP_409_CONFLICT)
        self.assertEqual(response.data["errors"][0]["code"], code)

    def test_folder_with_quizzes_is_kept(self):
        quiz = Quiz.objects.create(title="Quiz", creator=self.user, folder=self.grandchild)
        for folder in (self.grandchild, self.parent):
            with self.subTest(folder=folder.name):
                self.assert_conflict(self.delete(folder), "folder_not_empty")
        quiz.refresh_from_db()
        self.assertEqual(quiz.folder_id, self.grandchild.pk)
        self.assertEqual(Folder.objects.filter(name__in=["Parent", "Child", "Grandchild"]).count(), 3)

    def test_folder_can_be_deleted_after_its_quizzes_are(self):
        quiz = Quiz.objects.create(title="Quiz", creator=self.user, folder=self.grandchild)
        self.client.delete(reverse("quiz-detail", kwargs={"pk": quiz.pk}))

        self.assertEqual(self.delete(self.parent).status_code, status.HTTP_204_NO_CONTENT)
        self.assertFalse(Folder.objects.filter(name__in=["Parent", "Child", "Grandchild"]).exists())
        quiz.refresh_from_db()
        self.assertEqual(quiz.folder.folder_type, FolderType.TRASH)

    def test_folder_above_the_root_folder_is_kept(self):
        Folder.objects.filter(pk=self.root.pk).update(parent=self.child)
        for folder in (self.child, self.parent):
            with self.subTest(folder=folder.name):
                self.assert_conflict(self.delete(folder), "folder_contains_root")
        self.user.refresh_from_db()
        self.assertEqual(self.user.root_folder_id, self.root.pk)
