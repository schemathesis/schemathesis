import json
import logging
import time
import uuid
from enum import Enum
from typing import Literal, NewType

import graphql
import strawberry
from fastapi import FastAPI
from flask import Flask, Response, jsonify, request
from strawberry.fastapi import GraphQLRouter
from strawberry.flask.views import GraphQLView
from strawberry.schema.config import StrawberryConfig
from strawberry.types.scalar import ScalarDefinition

from test.apps.runtime import GraphQLApp

logging.getLogger("werkzeug").setLevel(logging.CRITICAL)


class _SpacedJson:
    # Keep spaced JSON separators; the GraphQL library's default formatting varies by version.
    def encode_json(self, data: object) -> str:
        return json.dumps(data)


class _View(_SpacedJson, GraphQLView):
    pass


class _Router(_SpacedJson, GraphQLRouter):
    pass


def _create_flask(endpoint: str, schema: strawberry.Schema) -> Flask:
    app = Flask("test_app")
    app.add_url_rule(endpoint, view_func=_View.as_view("graphql", schema=schema))
    return app


def _create_fastapi(endpoint: str, schema: strawberry.Schema) -> FastAPI:
    app = FastAPI()
    app.include_router(_Router(schema), prefix=endpoint)
    return app


def _wrap(schema: strawberry.Schema, endpoint: str, framework: Literal["flask", "fastapi"]) -> GraphQLApp:
    if framework == "flask":
        return GraphQLApp(server=_create_flask(endpoint, schema), kind="flask", endpoint=endpoint)
    return GraphQLApp(server=_create_fastapi(endpoint, schema), kind="fastapi", endpoint=endpoint)


BookID = NewType("BookID", str)


@strawberry.type
class Book:
    id: BookID
    title: str


def _book_id_config() -> StrawberryConfig:
    return StrawberryConfig(
        scalar_map={
            BookID: ScalarDefinition(
                name="BookID",
                description=None,
                specified_by_url=None,
                serialize=lambda v: v,
                parse_value=lambda v: v,
                parse_literal=None,
            ),
        },
    )


@strawberry.type
class DefaultBook:
    title: str
    author: "DefaultAuthor"


@strawberry.type
class DefaultAuthor:
    name: str
    books: list[DefaultBook]


def _make_default() -> strawberry.Schema:
    tolkien = DefaultAuthor(name="J.R.R Tolkien", books=[])
    jansson = DefaultAuthor(name="Tove Marika Jansson", books=[])

    books = {
        1: DefaultBook(title="The Fellowship of the Ring", author=tolkien),
        2: DefaultBook(title="The Two Towers", author=tolkien),
        3: DefaultBook(title="The Return of the King", author=tolkien),
        4: DefaultBook(title="Kometen kommer", author=jansson),
        5: DefaultBook(title="Trollvinter", author=jansson),
        6: DefaultBook(title="Farlig midsommar", author=jansson),
    }
    tolkien.books = [books[1], books[2], books[3]]
    jansson.books = [books[4], books[5], books[6]]

    authors = {1: tolkien, 2: jansson}

    def get_or_create_author(name: str) -> tuple[int, DefaultAuthor]:
        for author_id, author in authors.items():  # noqa: B007
            if author.name == name:
                break
        else:
            author = DefaultAuthor(name=name, books=[])
            author_id = len(authors) + 1
            authors[author_id] = author
        return author_id, author

    @strawberry.type
    class Query:
        @strawberry.field
        def getBooks(self) -> list[DefaultBook]:
            return list(books.values())

        @strawberry.field
        def getAuthors(self) -> list[DefaultAuthor]:
            return list(authors.values())

    @strawberry.type
    class Mutation:
        @strawberry.mutation
        def addBook(self, title: str, author: str) -> DefaultBook:
            for book in books.values():
                if book.title == title:
                    break
            else:
                _, found_author = get_or_create_author(author)
                book = DefaultBook(title=title, author=found_author)
                book_id = len(books) + 1
                books[book_id] = book
                found_author.books.append(book)
            return book

        @strawberry.mutation
        def addAuthor(self, name: str) -> DefaultAuthor:
            return get_or_create_author(name)[1]

    return strawberry.Schema(Query, Mutation)


def _make_use_after_create() -> strawberry.Schema:
    books: dict[str, Book] = {}

    @strawberry.type
    class Query:
        @strawberry.field
        def book(self, id: BookID) -> Book | None:
            if id in books:
                raise RuntimeError("planted: use-after-create")
            return None

    @strawberry.type
    class Mutation:
        @strawberry.mutation
        def addBook(self, title: str) -> Book:
            new_id = BookID(str(uuid.uuid4()))
            book = Book(id=new_id, title=title)
            books[new_id] = book
            return book

        @strawberry.mutation
        def updateBook(self, id: BookID, title: str) -> Book | None:
            if id in books:
                raise RuntimeError("planted: update-on-existing")
            return books.get(id)

    return strawberry.Schema(Query, Mutation, config=_book_id_config())


def _make_unknown_id_failure(*, fixed: bool) -> strawberry.Schema:
    @strawberry.type
    class Note:
        id: strawberry.ID
        text: str

    notes: dict[str, Note] = {}

    @strawberry.type
    class Query:
        @strawberry.field
        def note(self, id: strawberry.ID) -> Note | None:
            if notes and id not in notes and not fixed:
                raise RuntimeError("planted: unknown-id")
            return notes.get(id)

    @strawberry.type
    class Mutation:
        @strawberry.mutation
        def addNote(self, text: str) -> Note:
            note = Note(id=strawberry.ID(str(uuid.uuid4())), text=text)
            notes[note.id] = note
            return note

    return strawberry.Schema(Query, Mutation)


def _make_tombstone() -> strawberry.Schema:
    books: dict[str, Book] = {}
    deleted: set[str] = set()

    @strawberry.type
    class Query:
        @strawberry.field
        def book(self, id: BookID) -> Book | None:
            return books.get(id)

    @strawberry.type
    class Mutation:
        @strawberry.mutation
        def addBook(self, title: str) -> Book:
            new_id = BookID(str(uuid.uuid4()))
            book = Book(id=new_id, title=title)
            books[new_id] = book
            return book

        @strawberry.mutation
        def deleteBook(self, id: BookID) -> bool:
            if id in deleted:
                raise RuntimeError("planted: delete-after-delete")
            if books.pop(id, None) is not None:
                deleted.add(id)
            return True

        @strawberry.mutation
        def updateBook(self, id: BookID, title: str) -> Book | None:
            if id in books:
                raise RuntimeError("planted: update-on-existing")
            return None

    return strawberry.Schema(Query, Mutation, config=_book_id_config())


def _make_use_after_delete() -> strawberry.Schema:
    books: dict[str, Book] = {}
    deleted: set[str] = set()

    @strawberry.type
    class Query:
        @strawberry.field
        def book(self, id: BookID) -> Book | None:
            if id in deleted:
                raise RuntimeError("planted: use-after-delete")
            return books.get(id)

    @strawberry.type
    class Mutation:
        @strawberry.mutation
        def addBook(self, title: str) -> Book:
            new_id = BookID(str(uuid.uuid4()))
            book = Book(id=new_id, title=title)
            books[new_id] = book
            return book

        @strawberry.mutation
        def deleteBook(self, id: BookID) -> bool:
            if id in books:
                del books[id]
                deleted.add(id)
            return True

    return strawberry.Schema(Query, Mutation, config=_book_id_config())


def _make_slow_mutation() -> strawberry.Schema:
    books: dict[str, Book] = {}

    @strawberry.type
    class Query:
        @strawberry.field
        def book(self, id: BookID) -> Book | None:
            return books.get(id)

    @strawberry.type
    class Mutation:
        @strawberry.mutation
        def addBook(self, title: str) -> Book:
            new_id = BookID(str(uuid.uuid4()))
            book = Book(id=new_id, title=title)
            books[new_id] = book
            return book

        @strawberry.mutation
        def deleteBook(self, id: BookID) -> bool:
            time.sleep(2.0)
            books.pop(id, None)
            return True

    return strawberry.Schema(Query, Mutation, config=_book_id_config())


def _make_double_delete() -> strawberry.Schema:
    books: dict[str, Book] = {}
    deleted: set[str] = set()

    @strawberry.type
    class Query:
        @strawberry.field
        def book(self, id: BookID) -> Book | None:
            return books.get(id)

    @strawberry.type
    class Mutation:
        @strawberry.mutation
        def addBook(self, title: str) -> Book:
            new_id = BookID(str(uuid.uuid4()))
            book = Book(id=new_id, title=title)
            books[new_id] = book
            return book

        @strawberry.mutation
        def deleteBook(self, id: BookID) -> bool:
            if id in deleted:
                raise RuntimeError("planted: double-delete")
            if id in books:
                del books[id]
                deleted.add(id)
            return True

    return strawberry.Schema(Query, Mutation, config=_book_id_config())


def _make_generic_id(*, fixed: bool) -> strawberry.Schema:
    @strawberry.type
    class User:
        id: strawberry.ID
        name: str

    @strawberry.type
    class Author:
        id: strawberry.ID
        name: str

    @strawberry.type
    class Post:
        id: strawberry.ID
        title: str

    users: dict[str, User] = {}
    authors: dict[str, Author] = {}

    @strawberry.type
    class Query:
        @strawberry.field
        def user(self, id: strawberry.ID) -> User | None:
            if id in users and not fixed:
                raise RuntimeError("planted: use-user-after-create")
            return users.get(id)

        @strawberry.field
        def postsByAuthor(self, authorId: strawberry.ID) -> list[Post]:
            if authorId in authors and not fixed:
                raise RuntimeError("planted: posts-by-author")
            return []

    @strawberry.type
    class Mutation:
        @strawberry.mutation
        def addUser(self, name: str) -> User:
            new_id = strawberry.ID(str(uuid.uuid4()))
            user = User(id=new_id, name=name)
            users[new_id] = user
            return user

        @strawberry.mutation
        def addAuthor(self, name: str) -> Author:
            new_id = strawberry.ID(str(uuid.uuid4()))
            author = Author(id=new_id, name=name)
            authors[new_id] = author
            return author

    return strawberry.Schema(Query, Mutation)


def _make_input_object() -> strawberry.Schema:
    @strawberry.type
    class Author:
        id: strawberry.ID
        name: str

    @strawberry.input
    class UpdateAuthorInput:
        authorId: strawberry.ID
        name: str

    authors: dict[str, Author] = {}

    @strawberry.type
    class Query:
        @strawberry.field
        def author(self, id: strawberry.ID) -> Author | None:
            return authors.get(id)

    @strawberry.type
    class Mutation:
        @strawberry.mutation
        def addAuthor(self, name: str) -> Author:
            new_id = strawberry.ID(str(uuid.uuid4()))
            author = Author(id=new_id, name=name)
            authors[new_id] = author
            return author

        @strawberry.mutation
        def updateAuthor(self, input: UpdateAuthorInput) -> Author | None:
            if input.authorId in authors and input.name:
                raise RuntimeError("planted: input-object-update")
            return authors.get(input.authorId)

    return strawberry.Schema(Query, Mutation)


def _make_list_argument() -> strawberry.Schema:
    @strawberry.type(name="Book")
    class ListBook:
        id: strawberry.ID
        title: str

    books: dict[str, ListBook] = {}

    @strawberry.type
    class Query:
        @strawberry.field
        def booksByIds(self, bookIds: list[strawberry.ID]) -> list[ListBook]:
            if any(bid in books for bid in bookIds):
                raise RuntimeError("planted: batch-lookup-on-existing")
            return []

    @strawberry.type
    class Mutation:
        @strawberry.mutation
        def addBook(self, title: str) -> ListBook:
            new_id = strawberry.ID(str(uuid.uuid4()))
            book = ListBook(id=new_id, title=title)
            books[new_id] = book
            return book

    return strawberry.Schema(Query, Mutation)


def _make_non_id_pool() -> strawberry.Schema:
    @strawberry.type
    class Project:
        id: strawberry.ID
        fullPath: str

    projects = {
        "acme/web": Project(id=strawberry.ID("1"), fullPath="acme/web"),
        "acme/api": Project(id=strawberry.ID("2"), fullPath="acme/api"),
    }

    @strawberry.type
    class Query:
        @strawberry.field
        def projects(self) -> list[Project]:
            return list(projects.values())

    @strawberry.type
    class Mutation:
        @strawberry.mutation
        def moveIssue(self, projectPath: str, title: str) -> bool:
            if projectPath in projects:
                raise RuntimeError("planted: move-issue-to-real-project")
            return False

    return strawberry.Schema(Query, Mutation)


def _make_federated_subgraph() -> strawberry.Schema:
    @strawberry.federation.type(keys=["id"])
    class FederatedBook:
        id: strawberry.ID
        title: str

        @classmethod
        def resolve_reference(cls, id: strawberry.ID) -> "FederatedBook":
            return FederatedBook(id=id, title="Kafka on the Shore")

    @strawberry.type
    class Query:
        @strawberry.field
        def getBooks(self) -> list[FederatedBook]:
            return [FederatedBook(id=strawberry.ID("1"), title="Kafka on the Shore")]

    return strawberry.federation.Schema(Query)


def _make_coverage_inputs() -> strawberry.Schema:
    @strawberry.enum
    class Genre(Enum):
        DRAMA = "DRAMA"
        COMEDY = "COMEDY"

    @strawberry.input
    class Address:
        zip: str
        city: str | None = None

    @strawberry.input
    class Filter:
        genre: Genre
        address: Address | None = None
        tags: list[str] | None = None

    @strawberry.input(one_of=True)
    class Pick:
        id: strawberry.ID | None = strawberry.UNSET
        name: str | None = strawberry.UNSET

    @strawberry.type
    class Query:
        @strawberry.field
        def books(self, limit: int, filter: Filter, pick: Pick | None = None) -> int | None:
            return limit

    @strawberry.type
    class Mutation:
        @strawberry.field
        def addBook(self, title: str, genre: Genre = Genre.DRAMA) -> int | None:
            return len(title)

    return strawberry.Schema(Query, Mutation)


def coverage_inputs() -> GraphQLApp:
    return _wrap(_make_coverage_inputs(), "/graphql", "flask")


def lenient() -> GraphQLApp:
    # Responds to every operation with data and no errors, as a server that skips document validation would.
    schema = _make_coverage_inputs()
    app = Flask("test_app")

    @app.route("/graphql", methods=["POST"])
    def graphql_endpoint() -> object:
        query = request.json["query"]
        document = graphql.parse(query)
        operation = next(node for node in document.definitions if isinstance(node, graphql.OperationDefinitionNode))
        field = operation.selection_set.selections[0]
        assert isinstance(field, graphql.FieldNode)
        if field.name.value == "__schema":
            return jsonify(data=schema.execute_sync(query).data)
        return jsonify(data={field.name.value: None})

    return GraphQLApp(server=app, kind="flask", endpoint="/graphql")


def books(*, endpoint: str = "/graphql", framework: Literal["flask", "fastapi"] = "flask") -> GraphQLApp:
    return _wrap(_make_default(), endpoint, framework)


def federated_subgraph() -> GraphQLApp:
    return _wrap(_make_federated_subgraph(), "/graphql", "flask")


def from_schema(schema: strawberry.Schema, *, framework: Literal["flask", "fastapi"] = "flask") -> GraphQLApp:
    return _wrap(schema, "/graphql", framework)


def canned_response(payload: object, *, status_code: int = 200) -> GraphQLApp:
    # Responds to every query with `payload`, which lets a test send data no conforming server would.
    app = Flask("test_app")

    @app.route("/graphql", methods=["POST"])
    def graphql() -> tuple[str, int, dict[str, str]]:
        return json.dumps(payload), status_code, {"Content-Type": "application/json"}

    return GraphQLApp(server=app, kind="flask", endpoint="/graphql")


def use_after_create() -> GraphQLApp:
    return _wrap(_make_use_after_create(), "/graphql", "flask")


def unknown_id_failure(*, fixed: bool = False) -> GraphQLApp:
    return _wrap(_make_unknown_id_failure(fixed=fixed), "/graphql", "flask")


def tombstone_pool() -> GraphQLApp:
    return _wrap(_make_tombstone(), "/graphql", "flask")


def use_after_delete() -> GraphQLApp:
    return _wrap(_make_use_after_delete(), "/graphql", "flask")


def slow_mutation() -> GraphQLApp:
    return _wrap(_make_slow_mutation(), "/graphql", "flask")


def double_delete() -> GraphQLApp:
    return _wrap(_make_double_delete(), "/graphql", "flask")


def generic_id_pool(*, fixed: bool = False) -> GraphQLApp:
    return _wrap(_make_generic_id(fixed=fixed), "/graphql", "flask")


def input_object_pool() -> GraphQLApp:
    return _wrap(_make_input_object(), "/graphql", "flask")


def list_argument_pool() -> GraphQLApp:
    return _wrap(_make_list_argument(), "/graphql", "flask")


def non_id_pool() -> GraphQLApp:
    return _wrap(_make_non_id_pool(), "/graphql", "flask")


def _make_bare_slug() -> strawberry.Schema:
    @strawberry.type
    class Project:
        id: strawberry.ID
        slug: str

    seeded = {"acme-web": Project(id=strawberry.ID("1"), slug="acme-web")}

    @strawberry.type
    class Query:
        @strawberry.field
        def projects(self) -> list[Project]:
            return list(seeded.values())

        @strawberry.field
        def project(self, slug: str) -> Project | None:
            if slug in seeded:
                raise RuntimeError("planted: project-by-real-slug")
            return None

    return strawberry.Schema(Query)


def bare_slug() -> GraphQLApp:
    return _wrap(_make_bare_slug(), "/graphql", "flask")


def _make_relay_connection() -> strawberry.Schema:
    @strawberry.type
    class Product:
        id: strawberry.ID
        slug: str

    @strawberry.type
    class ProductEdge:
        node: Product

    @strawberry.type
    class ProductConnection:
        edges: list[ProductEdge]

    seeded = {f"chair-{n:02d}": Product(id=strawberry.ID(str(n)), slug=f"chair-{n:02d}") for n in range(1, 6)}

    @strawberry.type
    class Query:
        @strawberry.field
        def products(self) -> ProductConnection:
            return ProductConnection(edges=[ProductEdge(node=p) for p in seeded.values()])

    @strawberry.type
    class Mutation:
        @strawberry.mutation
        def archiveProduct(self, productSlug: str) -> bool:
            if productSlug in seeded:
                raise RuntimeError("planted: archive-product-by-real-slug")
            return False

    return strawberry.Schema(Query, Mutation)


def relay_connection() -> GraphQLApp:
    return _wrap(_make_relay_connection(), "/graphql", "flask")


_CHILDREN_BY_PARENT = {"1": ["c11", "c12"], "2": ["c21", "c22"], "3": []}
_LOCKERS_BY_PARENT = {"1": ["10", "x1"], "2": ["20"], "3": []}


def _make_parents_with_children() -> strawberry.Schema:
    @strawberry.type
    class Child:
        id: strawberry.ID

    @strawberry.type
    class Locker:
        id: strawberry.ID

    @strawberry.type
    class Parent:
        id: strawberry.ID

    @strawberry.type
    class Query:
        @strawberry.field
        def parents(self) -> list[Parent]:
            return [Parent(id=strawberry.ID(parent_id)) for parent_id in _CHILDREN_BY_PARENT]

        @strawberry.field
        def children(self, parentId: strawberry.ID) -> list[Child]:
            if parentId not in _CHILDREN_BY_PARENT:
                raise ValueError(f"Unknown parent `{parentId}`")
            return [Child(id=strawberry.ID(child_id)) for child_id in _CHILDREN_BY_PARENT[parentId]]

        @strawberry.field
        def child(self, parentId: strawberry.ID, childId: strawberry.ID) -> Child | None:
            if childId in _CHILDREN_BY_PARENT.get(parentId, []):
                return Child(id=childId)
            return None

        @strawberry.field
        def lockers(self, parentId: strawberry.ID) -> list[Locker]:
            return [Locker(id=strawberry.ID(locker)) for locker in _LOCKERS_BY_PARENT.get(parentId, [])]

        # Locker `x1` is not a number, so it fits no `number`.
        @strawberry.field
        def locker(self, parentId: strawberry.ID, number: int) -> Locker | None:
            if str(number) in _LOCKERS_BY_PARENT.get(parentId, []):
                return Locker(id=strawberry.ID(str(number)))
            return None

    return strawberry.Schema(Query)


class _RequestErrorStatusView(_View):
    # Like Apollo Server, a request that fails before execution gets status 400; its errors have no `path`.
    def dispatch_request(self) -> Response | str:
        response = super().dispatch_request()
        # The GraphiQL page comes as a string.
        if isinstance(response, str):
            return response
        payload = response.get_json(silent=True)
        errors = payload.get("errors") if isinstance(payload, dict) else None
        if errors and all("path" not in error for error in errors):
            response.status_code = 400
        return response


def parents_with_children() -> GraphQLApp:
    app = Flask("test_app")
    view = _RequestErrorStatusView.as_view("graphql", schema=_make_parents_with_children())
    app.add_url_rule("/graphql", view_func=view)
    return GraphQLApp(server=app, kind="flask", endpoint="/graphql")
