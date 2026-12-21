"""Rules that define which fields of a model a client can refer to in a request.

The ``only`` and ``exclude`` arguments of :meth:`APIManager.create_api` hide fields of a model from a client. It is not
enough to omit such fields from responses: a client must not be able to filter or sort by them, follow them to other
resources, or change them.

The checks are applied to what the *client* sent, as opposed to the result of preprocessors, so an application can still
use hidden fields in filters and values that it adds in preprocessors.

"""
from functools import cached_property
from itertools import chain
from typing import Any
from typing import Callable
from typing import Dict
from typing import Iterable
from typing import List
from typing import Optional
from typing import Set

from sqlalchemy import inspect
from sqlalchemy.ext.associationproxy import AssociationProxy
from sqlalchemy.ext.associationproxy import AssociationProxyInstance
from sqlalchemy.orm import configure_mappers
from sqlalchemy.orm.base import MANYTOONE

from .exceptions import BadRequest
from .helpers import get_column_name
from .helpers import get_related_model
from .helpers import is_proxy
from .serialization import UnknownAttribute
from .serialization import UnknownRelationship


def _names(fields: Optional[Iterable]) -> Set[str]:
    return {get_column_name(field) for field in fields or ()}


def is_column_proxy(attribute: Any) -> bool:
    """Whether the attribute is an association proxy to a column of a related model, as opposed to a proxy to another relationship.

    The latter are handled as any other relationship.

    """
    return isinstance(attribute, AssociationProxyInstance) and not is_proxy(attribute)


class FieldAccess:
    """Access rules for the fields of a single API.

    `primary_key` is always readable, since its value is the ``id`` of a resource.

    `only`, `exclude`, `additional_attributes` and `write_only` are as described in :meth:`APIManager.create_api`.

    """

    def __init__(self, model, primary_key: str, only=None, exclude=None, additional_attributes=None, write_only=None):
        self.model = model
        self._primary_key = primary_key
        self._only = None if only is None else _names(only)
        self._exclude = _names(exclude)
        self._additional_attributes = _names(additional_attributes)
        self._write_only = _names(write_only)

    @cached_property
    def _aliases(self) -> Dict[str, str]:
        return {name: synonym.name for name, synonym in inspect(self.model).synonyms.items()}

    @cached_property
    def _foreign_keys(self) -> Dict[str, Set[str]]:
        """Names of foreign keys, mapped to names of the relationships that use them."""
        mapper = inspect(self.model)
        foreign_keys: Dict[str, Set[str]] = {}
        for relationship in mapper.relationships:
            if relationship.direction is MANYTOONE:
                columns = {local for local, _ in relationship.local_remote_pairs}
                for attribute in mapper.column_attrs:
                    if columns.intersection(attribute.columns):
                        foreign_keys.setdefault(attribute.key, set()).add(relationship.key)
        return foreign_keys

    @cached_property
    def _column_proxies(self) -> Dict[str, str]:
        """Names of association proxies to columns, mapped to names of the relationships that they go through."""
        proxies = {}
        for name, descriptor in inspect(self.model).all_orm_descriptors.items():
            if isinstance(descriptor, AssociationProxy) and is_column_proxy(getattr(self.model, name)):
                proxies[name] = descriptor.target_collection
        return proxies

    def is_explicitly_allowed(self, name: str) -> bool:
        """Whether the field was explicitly listed in the arguments, as opposed to being available by default."""
        return name in self._write_only or name in (self._additional_attributes if self._only is None else self._only)

    def is_readable(self, name: str) -> bool:
        """Whether a client is allowed to know the value of the field."""
        if name == self._primary_key:
            return True
        # Such columns are never serialized
        if name.startswith('__'):
            return False
        if name in self._write_only or name in self._exclude:
            return False
        if self.is_explicitly_allowed(name):
            return True

        # Other names of the same data
        if name in self._aliases:
            return self.is_readable(self._aliases[name])
        if name in self._column_proxies:
            return self.is_readable(self._column_proxies[name])

        # A foreign key is the same information as the relationship that uses it
        relationships = self._foreign_keys.get(name)
        if relationships:
            return any(self.is_readable(relationship) for relationship in relationships)

        return self._only is None

    def is_writable(self, name: str) -> bool:
        """Whether a client is allowed to set the value of the field."""
        return name in self._write_only or self.is_readable(name)


class RequestValidator:
    """Checks names of the fields that a client refers to in a request.

    Names that do not exist on a model are not reported as hidden: they may be known to a preprocessor or to a custom
    deserializer. If they are not, then they are rejected later, with the same error message.

    `api_manager` is used to find access rules for related models.

    `access` is the rules for the primary model of the request.

    """

    def __init__(self, api_manager, access: FieldAccess):
        self._api_manager = api_manager
        self._access = access
        # Back references are not visible on a model until its mapper is configured
        configure_mappers()

    def _rules_for(self, model) -> List[FieldAccess]:
        """Returns rules of every API that may be used to serialize instances of the model, including its subclasses."""
        rules = {class_: info.access for class_, info in self._api_manager.created_apis_for.items()}
        # There may be several APIs for the same model, use the one that is handling the request
        rules[self._access.model] = self._access
        return [rules[mapper.class_] for mapper in inspect(model).self_and_descendants if mapper.class_ in rules]

    def _is_hidden(self, model, name: Any) -> bool:
        return isinstance(name, str) and hasattr(model, name) and not self._is_readable(model, name)

    def _is_readable(self, model, name: str) -> bool:
        return self._is_allowed(model, name, FieldAccess.is_readable)

    def _is_writable(self, model, name: str) -> bool:
        return self._is_allowed(model, name, FieldAccess.is_writable)

    def _is_allowed(self, model, name: str, is_allowed: Callable[[FieldAccess, str], bool]) -> bool:
        rules = self._rules_for(model)
        # If there are no rules, then the model is not exposed by any API
        if not rules or not all(is_allowed(access, name) for access in rules):
            return False

        # Value of an association proxy to a column is the value of that column
        remote = getattr(model, name)
        if not is_column_proxy(remote) or all(access.is_explicitly_allowed(name) for access in rules):
            return True
        while isinstance(remote, AssociationProxyInstance):
            remote = remote.remote_attr
        return self._is_allowed(remote.class_, remote.key, is_allowed)

    def _related_model(self, model, name: Any):
        """Returns the model on the other side of the relationship, or ``None`` if a client should not know about it."""
        related_model = get_related_model(model, name)
        if related_model is None or not self._is_readable(model, name) or not self._rules_for(related_model):
            return None
        return related_model

    def is_readable_relationship(self, name: str) -> bool:
        """Whether the primary model has such relationship, and a client is allowed to see it."""
        return get_related_model(self._access.model, name) is not None and self._is_readable(self._access.model, name)

    def is_writable_relationship(self, name: str) -> bool:
        """Whether the primary model has such relationship, and a client is allowed to change it."""
        model = self._access.model
        return get_related_model(model, name) is not None and self._is_writable(model, name)

    def validate_document(self, document: Any):
        """Raises :exc:`UnknownField` if a client tries to set a field of the primary model that is not available to it."""
        model = self._access.model
        data = document.get('data') if isinstance(document, dict) else None
        if not isinstance(data, dict):
            return

        attributes = data.get('attributes')
        # The default deserializer accepts attributes on the top level of the resource object as well
        fields = chain(attributes if isinstance(attributes, dict) else (), data.keys() - {'type', 'id', 'attributes', 'relationships'})
        for field in fields:
            if hasattr(model, field) and not self._is_writable(model, field):
                raise UnknownAttribute(field)

        relationships = data.get('relationships')
        for field in relationships if isinstance(relationships, dict) else ():
            if hasattr(model, field) and not self.is_writable_relationship(field):
                raise UnknownRelationship(field)

    def validate_filters(self, filters: Any, model=None):
        """Raises :exc:`BadRequest` if any of the filters refer to a field that is not available to the client.

        Only names are checked here. Malformed filters are ignored, since they are rejected when a query is built.

        """
        if isinstance(filters, list):
            for filter_ in filters:
                self._validate_filter(model or self._access.model, filter_)

    def _validate_filter(self, model, filter_: Any):
        if not isinstance(filter_, dict):
            return

        for operator in ('or', 'and'):
            self.validate_filters(filter_.get(operator), model)

        # The left and the right sides of the comparison
        for name in (filter_.get('name'), filter_.get('field')):
            if self._is_hidden(model, name):
                raise BadRequest(details=f'Invalid filter object: No such field "{name}"')

        name = filter_.get('name')
        if filter_.get('op') in ('has', 'any') and isinstance(name, str) and hasattr(model, name):
            related_model = self._related_model(model, name)
            if related_model is None:
                raise BadRequest(details=f'Invalid filter object: No such field "{name}"')
            self._validate_filter(related_model, filter_.get('val'))

    def validate_sort(self, sort: Any, model=None):
        """Raises :exc:`BadRequest` if any of the sorting rules refer to a field that is not available to the client."""
        for _, path in sort or ():
            current_model = model or self._access.model
            *relationships, name = path.split('.')
            for relationship in relationships:
                current_model = self._related_model(current_model, relationship)
                if current_model is None:
                    raise BadRequest(details=f'Invalid sorting: No such field {relationship}')
            if self._is_hidden(current_model, name):
                raise BadRequest(details=f'Invalid sorting: No such field {name}')

    def validate_include(self, include: Iterable[str], model=None):
        """Raises :exc:`BadRequest` if any of the paths lead to a resource that is not available to the client."""
        for path in include:
            current_model = model or self._access.model
            for relationship in path.split('.'):
                current_model = self._related_model(current_model, relationship)
                if current_model is None:
                    raise BadRequest(details=f'Invalid inclusion: No such relationship "{path}"')
